"""Bank mail routing; models propose, backend validates and owns ledger writes."""

import json
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta
from email.utils import parseaddr
from pathlib import Path

from bs4 import BeautifulSoup
from filelock import FileLock

import assets
from api_requset import AgentUnreachable, call_bank_agent
from bank_mail_fields import normalize_fields
from bank_regex_regression import MAX_GENERATIONS, _transient, cached_examples, generate_checked
from mail_ids import with_aliases
from zhenze import BankMailRules, atomic_json, is_cash_withdrawal


def apply_bank_action(conn, msgid, account_number, mail_type, fields, decision, mail_text):
    """Caller supplies one SQLite transaction; msgid is the stable operation key."""
    action = decision["action"]
    allowed = {"repayment": {"repayment"}, "credit": {"income", "refund", "transfer"}}
    if action not in allowed.get(mail_type, set()):
        raise assets.AssetError("Action conflicts with the matched mail type")
    if not {"time", "amount", "currency"} <= fields.keys():
        raise assets.AssetError("Missing extracted financial fields")
    account = assets.get_account(conn, account_number)
    code = assets.currency(account["CurrencyType"])
    if code != fields["currency"]:
        raise assets.AssetError("Cross-currency mail requires confirmed settlement")
    effective = assets.timestamp(fields["time"])
    if effective > assets.utc_now():
        raise assets.AssetError("Future notification cannot be posted")
    amount = assets.minor_amount(fields["amount"], code)
    if amount <= 0:
        raise assets.AssetError("Non-positive amount")
    evidence = decision.get("evidence") or {}
    status = evidence.get("status", "")
    if not status or status not in mail_text:
        raise assets.AssetError("Completed-status evidence is missing")
    # A short quote must not hide a qualifier in the surrounding source sentence.
    surrounding = []
    for match in re.finditer(re.escape(status), mail_text):
        before = re.split(r"[\r\n。！？!?]", mail_text[:match.start()])[-1]
        after = re.split(r"[\r\n。！？!?]", mail_text[match.end():])[0]
        surrounding.append(before + status + after)
    if re.search(r"予定|未完了|失敗|取消|将于|预计|失败|未到账|未完成|未入金|pending|failed|scheduled|not\s+(?:received|completed|credited|refunded)", "\n".join(surrounding), re.I):
        raise assets.AssetError("Status does not confirm completion")
    if not re.search(r"完了|入金|到账|已收|已还|成功|受取|受け取|着金|返品|返金|received|completed|successful|credited|refunded", status, re.I):
        raise assets.AssetError("No explicit completed/received event in status evidence")
    source = {"msgid": msgid, "action": action, "amount": fields["amount"], "currency": code,
              "effective_at": effective, "account_number": account_number,
              "counterparty_account_number": decision.get("counterparty_account_number"),
              "original_dealing_number": decision.get("original_dealing_number"),
              "source_name": decision.get("source_name", ""), "evidence": evidence}

    def post(key):
        if action == "income":
            if account["AccountType"] == "credit":
                raise assets.AssetError("A credit-account deposit needs repayment/refund classification")
            return assets.record_income(conn, source, key)
        if action in {"repayment", "transfer"}:
            other = assets.get_account(conn, decision.get("counterparty_account_number"))
            quote = evidence.get("counterparty", "")
            if not quote or quote not in mail_text or not other["AccountName"] or other["AccountName"] not in quote:
                raise assets.AssetError("Other account is not explicitly identified in the mail")
            if other["AccountNumber"] == account_number or assets.currency(other["CurrencyType"]) != code:
                raise assets.AssetError("Transfer requires distinct accounts in the same currency")
            if action == "repayment":
                return assets.record_credit_repayment(conn, account_number, {
                    "from_account_number": other["AccountNumber"], "amount": fields["amount"],
                    "effective_at": effective, "reference": msgid, "note": "Bank mail repayment",
                }, key)
            if "credit" in {account["AccountType"], other["AccountType"]}:
                raise assets.AssetError("Credit-account transfers must use repayment/refund handling")
            outgoing = assets._append(conn, other["AccountNumber"], -amount, "transfer_out", effective, key, source=source)
            incoming = assets._append(conn, account_number, amount, "transfer_in", effective, key, source=source)
            assets._refresh(conn, [account_number, other["AccountNumber"]])
            return {"outgoing_change_id": outgoing, "incoming_change_id": incoming}
        original = assets.read_dealing(conn, decision.get("original_dealing_number"))
        quote = evidence.get("original", "")
        if not original or not original.get("msgid") or not quote or quote not in mail_text or str(original["msgid"]) not in quote:
            raise assets.AssetError("Refund needs an explicit reference to the original bill")
        entry = assets._active_entry(conn, "DealingNumber", original["DealingNumber"], "expense")
        if not entry or entry["AccountNumber"] != account_number or entry["Currency"] != code:
            raise assets.AssetError("Refund has no matching account expense")
        prior = conn.execute("SELECT COALESCE(SUM(ChangeAmount),0) FROM AccountChange WHERE DealingNumber=? AND ChangeType='refund'",
                             (original["DealingNumber"],)).fetchone()[0]
        if prior + amount > -entry["ChangeAmount"]:
            raise assets.AssetError("Refund exceeds the original expense")
        change = assets._append(conn, account_number, amount, "refund", effective, key,
                                dealing_number=original["DealingNumber"], source=source)
        assets._refresh(conn, [account_number])
        return {"change_id": change, "original_dealing_number": original["DealingNumber"]}

    return assets.run_operation(conn, "bank-mail:" + msgid, "bank_mail.post", source, post)


GMAIL_API_ID = re.compile(r"[0-9a-f]{12,20}")
TWIN_WINDOW = timedelta(minutes=3)
# A receipt's printed time and the bank's debit time for one purchase are minutes apart at most.
RECEIPT_WINDOW = timedelta(minutes=10)
# One mail is tried this many times, an hour apart, before it is left to the user.
MAX_ATTEMPTS = 3
RETRY_SECONDS = 3600


def mail_connection(msgid):
    """Which way Gmail gave this mail ID: "api" (Google sign-in) or "imap" (app password); None for anything else."""
    value = str(msgid or "")
    if value.startswith("gimap_"):
        return "imap"
    return "api" if GMAIL_API_ID.fullmatch(value) else None


class BankMailProcessor:
    def __init__(self, db, agent_url, bank_name, sender, account_number, *, rules_dir=None, state_path=None, agent_call=None, account_ref=""):
        self.db, self.agent_url = db, agent_url
        self.sender, self.account_number = sender, account_number
        self.account_ref = account_ref
        self.candidate_mails = {}
        self.rules = BankMailRules.for_sender(sender, [bank_name], rules_dir)
        self.state_path = Path(state_path or str(db.DBname) + ".bank_mail_state.json")
        self.agent_call = agent_call or call_bank_agent

    def _state(self):
        if self.state_path.exists():
            with self.state_path.open(encoding="utf-8") as source:
                return json.load(source)
        return {}

    def _update(self, msgid, record):
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        with FileLock(str(self.state_path) + ".lock", timeout=5):
            state = self._state()
            state[msgid] = record
            atomic_json(self.state_path, state)

    def eligible(self, msgid):
        if not self.db.R_for_DoneList(msgid):
            return False
        state = self._state()
        own = state.get(msgid, {})
        if own.get("notice") == "owed" or self._unreported(own):
            # Handling has ended; the mail comes back only so that the user can be told.
            return own.get("retry_at", 0) <= time.time()
        # The same mail handled under its other Gmail ID (e.g. sent for review) keeps that outcome.
        record = next((state[i] for i in with_aliases(msgid) if i in state), {})
        return record.get("status") != "review" and record.get("attempts", 0) < MAX_ATTEMPTS and record.get("retry_at", 0) <= time.time()

    @staticmethod
    def _unreported(record):
        # Every try is used, nothing was posted and nothing was said: the caller of a debit failed without reporting,
        # the app stopped during the last try, or an earlier version left the mail there. The user is still owed
        # the notice.
        return (record.get("attempts", 0) >= MAX_ATTEMPTS and record.get("status") in {"debit", "retry"}
                and "notice" not in record)

    @staticmethod
    def _stalled_notice():
        return "银行邮件待确认", f"自动处理连续 {MAX_ATTEMPTS} 次失败，已停止重试，这封邮件没有记账。请核对后手动处理。"

    def _call(self, operation, payload):
        return self.agent_call(self.agent_url, operation, payload)

    def eligible_mail(self, gmail, msgid):
        if not self.eligible(msgid):
            return False
        if not self.account_ref:
            return True
        from initialization import mail_text
        data = gmail.get_mail_data(msgid)
        if self.account_ref not in mail_text(data):
            return False
        # Reuse the selected bodies when processing the ten-message daily batch.
        self.candidate_mails[msgid] = data
        return True

    def _already_recorded(self, msgid):
        # Exact source identity only (this mail under either Gmail ID); similar amounts or merchants do not prove it.
        return any(self._recorded_as(value) for value in with_aliases(msgid))

    def _recorded_as(self, msgid):
        with closing(sqlite3.connect(self.db.DBname, timeout=10)) as conn:
            queries = (
                ("SELECT 1 FROM DealingData WHERE msgid=? LIMIT 1", msgid),
                ("SELECT 1 FROM IncomeData WHERE json_valid(SourceJSON) "
                 "AND json_extract(SourceJSON, '$.msgid')=? LIMIT 1", msgid),
                ("SELECT 1 FROM AccountChange WHERE json_valid(SourceJSON) "
                 "AND json_extract(SourceJSON, '$.msgid')=? LIMIT 1", msgid),
                ("SELECT 1 FROM AssetOperation WHERE OperationID=? LIMIT 1", "bank-mail:" + msgid),
            )
            return any(conn.execute(sql, (value,)).fetchone() for sql, value in queries)

    def _posted_another_way(self, msgid, fields):
        """The debit this mail reports, already posted from the same mail reached another way. DoneList keeps one
        connection from posting a mail twice, but Google sign-in and an app password give that mail different IDs,
        so after switching, recent mail looks new. A transaction on this account with the same amount within three
        minutes, posted from the other connection or before mail IDs were kept, is that mail; one from this same
        connection is a different mail (DoneList saw to that) and is never matched."""
        here = mail_connection(msgid)
        if here is None:
            return None
        minute = lambda value: datetime.fromisoformat(str(value)[:16])   # wall time to the minute, as both store it
        try:
            when = minute(fields["time"])
        except (KeyError, ValueError):
            return None
        days = ((when - timedelta(days=1)).date().isoformat(), (when + timedelta(days=1)).date().isoformat())
        with closing(sqlite3.connect(self.db.DBname, timeout=10)) as conn:
            rows = conn.execute("""SELECT DealingNumber, msgid, ISOtime FROM DealingData WHERE AccountNumber=? AND price=?
                AND substr(ISOtime, 1, 10) BETWEEN ? AND ?""", (self.account_number, str(fields["amount"]), *days)).fetchall()
        for number, other, iso in rows:
            # Receipts (ocr:…) and 163 mail are other sources, not this mail reached another way.
            if mail_connection(other) == here or (other not in (None, "") and mail_connection(other) is None):
                continue
            try:
                if abs(minute(iso) - when) <= TWIN_WINDOW:
                    return number
            except ValueError:
                continue
        return None

    def _receipt_bill(self, conn, msgid, fields, code):
        """The bill a receipt (a photo or a payment screenshot, msgid "ocr:…") recorded for this debit before the bank
        mail arrived: same currency and amount, within ten minutes, with no account yet or this account, and not
        already taken by another bank mail. Returns (DealingNumber, AccountNumber) of the only such bill, else None:
        two candidates are left alone rather than guessed."""
        try:
            when = datetime.fromisoformat(assets.timestamp(fields["time"]))
            amount = float(str(fields["amount"]))
        except (KeyError, ValueError, assets.AssetError):
            return None
        rows = conn.execute("""SELECT DealingNumber, ISOtime, AccountNumber FROM DealingData
            WHERE msgid LIKE 'ocr:%' AND CurrencyTypeNumber=? AND ABS(price - ?) <= 0.01000001
            AND (AccountNumber IS NULL OR AccountNumber='' OR AccountNumber=?)""",
            (assets.currency_number(code), amount, self.account_number)).fetchall()
        mine = ["bank-mail:" + value for value in with_aliases(msgid)]
        found = []
        for number, iso, account in rows:
            try:
                near = abs(datetime.fromisoformat(assets.timestamp(iso)) - when) <= RECEIPT_WINDOW
            except assets.AssetError:
                continue
            # Taken by another bank mail: that one was this receipt's debit, so this mail is a second purchase.
            taken = conn.execute("""SELECT 1 FROM AssetOperation WHERE Kind='bank_mail.receipt'
                AND json_extract(ResultJSON, '$.DealingNumber')=? AND OperationID NOT IN (%s) LIMIT 1""" % ",".join("?" * len(mine)),
                (number, *mine)).fetchone()
            if near and not taken:
                found.append((number, account))
        return found[0] if len(found) == 1 else None

    def _settle_receipt(self, msgid, fields, code):
        """Bank debit after its receipt: the receipt's bill already holds the purchase (often with its item lines), so
        the debit lands there instead of a second bill. A bill with no account gets this account and its balance
        change; one already on this account only records that this mail is accounted for. One transaction, keyed
        by the mail, so a retry or the mail under its other Gmail ID changes nothing more."""
        with closing(sqlite3.connect(self.db.DBname, timeout=10)) as conn:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                found = self._receipt_bill(conn, msgid, fields, code)
                if found is None:
                    return None
                number, account = found

                def settle(key):
                    if account not in (None, ""):
                        return {"DealingNumber": number, "merged": False}
                    before = assets.read_dealing(conn, number)
                    conn.execute("UPDATE DealingData SET AccountNumber=? WHERE DealingNumber=?", (self.account_number, number))
                    # The bank has charged the card: over its credit limit the bill keeps the account and stays
                    # unlinked instead of the whole merge being refused.
                    sync = assets.apply_dealing_change(conn, before, assets.read_dealing(conn, number), key, automatic=True)
                    return {"DealingNumber": number, "merged": True, "balance_sync": sync}

                source = {"msgid": msgid, "dealing_number": number, "amount": str(fields["amount"]), "currency": code,
                          "time": str(fields["time"]), "account_number": self.account_number}
                result = assets.run_operation(conn, "bank-mail:" + msgid, "bank_mail.receipt", source, settle)
                conn.execute("INSERT INTO DoneList (MsgID) SELECT ? WHERE NOT EXISTS (SELECT 1 FROM DoneList WHERE MsgID=?)", (msgid, msgid))
        return result

    def _done(self, msgid):
        # DBmanage's legacy writer swallows SQLite errors; this path must not.
        with closing(sqlite3.connect(self.db.DBname, timeout=10)) as conn:
            with conn:
                conn.execute("INSERT INTO DoneList (MsgID) SELECT ? WHERE NOT EXISTS (SELECT 1 FROM DoneList WHERE MsgID=?)", (msgid, msgid))

    def _notice(self, mail, decision, confirmation):
        if self._already_recorded(mail["msgid"]):
            return {"skipped": True, "reason": "already_recorded"}
        return self._call("notice", {**mail, "title": decision["title"], "content": decision["content"],
                                    "needs_confirmation": confirmation})

    def _finish_nonfinancial(self, mail, decision, record):
        action = decision["action"]
        if action not in {"ignore", "reminder", "review"}:
            raise ValueError("Invalid notification decision")
        if action != "ignore":
            self._notice(mail, decision, action == "review")
        if action in {"ignore", "reminder"}:
            self._done(mail["msgid"])
        record.update(status="ignored" if action == "ignore" else action, retry_at=0)
        self._update(mail["msgid"], record)

    def _give_up(self, gmail, msgid, record, data, title, text):
        """Automatic handling of this mail has ended with nothing posted, so the user is asked once to look at it.
        The mail stays out of DoneList. What to say is saved first: a notice that cannot be published now stays
        owed, and process() tries only the notice again after the wait."""
        if record.get("error"):
            text += "\n最后一次错误：" + record["error"][:200]
        record.update(status="review", notice="owed", notice_title=title, notice_text=text)
        self._tell(gmail, msgid, record, data)

    def _tell(self, gmail, msgid, record, data=None):
        """Publish the owed notice. Never raises: the notice of one mail must not stop the others."""
        record["retry_at"] = time.time() + RETRY_SECONDS
        try:
            self._update(msgid, record)
            mail = self._lenient_mail(msgid, gmail.get_mail_data(msgid) if data is None else data)
            told = self._notice(mail, {"title": record["notice_title"],
                                       "content": self._named(mail) + "：" + record["notice_text"]}, True) or {}
            if told.get("skipped"):
                # The ledger already has this mail (a write whose answer was lost): nothing to ask, and it is done.
                self._done(msgid)
                record.update(status="already_recorded")
            record.update(notice="skipped" if told.get("skipped") else "sent", retry_at=0)
            self._update(msgid, record)
        except Exception as error:
            print(f"Bank mail notice deferred {msgid}: {type(error).__name__}: {error}")

    def _lenient_mail(self, msgid, data):
        # Lenient where _process is strict: an odd sender, subject or body may be why handling ended.
        body = data.get("body_text") or BeautifulSoup(data.get("body_html") or "", "html.parser").get_text("\n")
        return {"bank_name": self.rules.bank_name, "msgid": msgid,
                "sender": str(data.get("from") or self.sender)[:300],
                "subject": str(data.get("subject") or "")[:2000],
                "body": body.strip()[:200000] or "（正文为空）",
                "received_at": str(data.get("date") or "")[:100]}

    @staticmethod
    def _named(mail):
        received = str(mail.get("received_at") or "")[:100]
        return "邮件「" + str(mail.get("subject") or "")[:200] + "」" + ("（" + received + "）" if received else "")

    @staticmethod
    def _debit_text(fields):
        return "（商家：{merchant}，金额：{amount} {currency}，时间：{time}）".format(
            **{key: fields.get(key, "") for key in ("merchant", "amount", "currency", "time")}) if fields else ""

    @classmethod
    def _debit_notice(cls, record):
        debit = cls._debit_text(record.get("fields") or {})
        return "银行扣款待确认", (f"已识别为一笔扣款{debit}，但分类或写入账本连续 {MAX_ATTEMPTS} 次失败，"
                                 "已停止自动重试，这笔扣款没有记账。请核对后手动记录。")

    def _over_limit(self, msgid):
        # The write result kept with the bill's operation says why a bill is not linked to its account's balance.
        with closing(sqlite3.connect(self.db.DBname, timeout=10)) as conn:
            return conn.execute(
                """SELECT 1 FROM DealingData d JOIN AssetOperation o ON json_valid(o.ResultJSON)
                   AND json_extract(o.ResultJSON, '$.DealingNumber') = d.DealingNumber
                   AND json_extract(o.ResultJSON, '$.balance_sync.reason') = 'credit_limit_exceeded'
                   WHERE d.msgid = ? LIMIT 1""", (msgid,)).fetchone() is not None

    def _warn_over_limit(self, mail, fields):
        """The bill is in the ledger, but the card's credit limit kept it out of the account's debt, and nothing
        else shows that: the user is told. Best effort, since the bill itself is safe either way."""
        try:
            self._call("notice", {
                **mail, "title": "信用卡消费未计入欠款", "needs_confirmation": True,
                "content": self._named(mail) + "：这笔扣款" + self._debit_text(fields or {}) + "已记入账本，"
                           "但超出该账户的信用额度，没有计入欠款。请先调整信用额度，再用余额校准更正该账户的欠款。"})
        except Exception as error:
            print(f"Bank mail over-limit notice skipped {mail['msgid']}: {type(error).__name__}: {error}")

    def debit_written(self, msgid, gmail=None):
        """The debit process() handed out is in the ledger; only now is the retry state of the mail cleared. With
        the mailbox given, a bill the credit limit kept out of the balance is reported to the user."""
        record = self._state().get(msgid, {})
        fields = record.get("fields")
        record.update(attempts=0, retry_at=0, status="debit")
        record.pop("fields", None)
        record.pop("error", None)
        self._update(msgid, record)
        if gmail is None:
            return
        try:
            if self._over_limit(msgid):
                self._warn_over_limit(self._lenient_mail(msgid, gmail.get_mail_data(msgid)), fields)
        except Exception as error:
            print(f"Bank mail over-limit check skipped {msgid}: {type(error).__name__}: {error}")

    def debit_failed(self, gmail, msgid, error, transient=False):
        """The debit process() handed out could not be classified or written. process() counted this try and set
        the wait before handing it out, so the mail comes back after the wait, MAX_ATTEMPTS times at most; then
        the user is asked to record it. Not reaching the Agent (transient) says nothing about the mail and cost
        nothing: it is not counted and the mail is tried again next round, as soon as the Agent is up."""
        record = self._state().get(msgid, {})
        if transient:
            record["attempts"] = max(0, record.get("attempts", 0) - 1)
            record["retry_at"] = 0
        record.update(status="retry", error=str(error)[:500])
        self._update(msgid, record)
        print(f"Bank mail debit deferred {msgid}: {str(error)[:200]}")
        if record.get("attempts", 0) >= MAX_ATTEMPTS:
            self._give_up(gmail, msgid, record, None, *self._debit_notice(record))

    def process(self, gmail, msgid):
        # Daily and full workflows already share a DB lock; also protect direct calls.
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        with FileLock(str(self.state_path) + ".run.lock", timeout=0):
            if not self.eligible(msgid):
                return None
            data = self.candidate_mails.pop(msgid, None)
            if data is None and self.account_ref:
                data = gmail.get_mail_data(msgid)
            if data is not None:
                from initialization import mail_text
                if self.account_ref not in mail_text(data):
                    return None
            record = self._state().get(msgid, {})
            if record.get("notice") == "owed":
                self._tell(gmail, msgid, record, data)
                return None
            if self._unreported(record):
                notice = self._debit_notice(record) if record.get("status") == "debit" else self._stalled_notice()
                self._give_up(gmail, msgid, record, data, *notice)
                return None
            record.update(attempts=record.get("attempts", 0) + 1, retry_at=time.time() + RETRY_SECONDS)
            self._update(msgid, record)
            generations = record.get("regex_generations", 0)
            try:
                return self._process(gmail, msgid, record, data)
            except Exception as error:
                record.pop("proposal", None)
                if _transient(error):
                    # The model service or the Agent was unavailable, which says nothing about this mail: neither
                    # this try nor the rule generation reserved for the failed call is counted, so an outage of any
                    # length cannot end the mail's automatic handling. A busy model is left alone for the wait; an
                    # Agent that could not be reached at all (still starting) costs nothing to ask again next round.
                    record["attempts"] = max(0, record.get("attempts", 0) - 1)
                    if record.get("regex_generations", 0) > generations:
                        record["regex_generations"] -= 1
                    if isinstance(error, AgentUnreachable):
                        record["retry_at"] = 0
                exhausted = record.get("regex_generations", 0) >= MAX_GENERATIONS
                record.update(error=str(error)[:500], status="review" if exhausted else "retry")
                self._update(msgid, record)
                print(f"Bank mail deferred {msgid}: {type(error).__name__}: {error}")
                if exhausted:
                    self._give_up(gmail, msgid, record, data, "银行邮件待确认",
                                  f"尝试 {MAX_GENERATIONS} 次后仍无法识别这种邮件的格式，已停止自动处理，"
                                  "这封邮件没有记账。请核对后手动处理。")
                elif record["attempts"] >= MAX_ATTEMPTS:
                    self._give_up(gmail, msgid, record, data, *self._stalled_notice())
                return None

    def _process(self, gmail, msgid, record, data=None):
        if self._already_recorded(msgid):
            self._done(msgid)
            record.update(status="already_recorded", retry_at=0)
            self._update(msgid, record)
            return None
        data = gmail.get_mail_data(msgid) if data is None else data
        if parseaddr(data.get("from", ""))[1].lower() != self.sender.lower():
            raise ValueError("Mail sender differs from configured bank address")
        body = data.get("body_text") or BeautifulSoup(data.get("body_html", ""), "html.parser").get_text("\n")
        body = body.replace("\r\n", "\n").replace("\r", "\n").strip()
        if not body or len(body) > 200000:
            raise ValueError("Empty or oversized bank mail; nothing was sent or posted")
        mail = {"bank_name": self.rules.bank_name, "msgid": msgid, "sender": data["from"],
                "subject": data.get("subject", ""), "body": body, "received_at": data.get("date", "")}
        text = "Subject: " + mail["subject"] + "\n" + body
        if is_cash_withdrawal(text):
            self._finish_nonfinancial(mail, {
                "action": "review", "title": "银行取款通知待确认",
                "content": "检测到现金取款通知，未作为消费记账，也未调整账户余额。请确认转出账户和现金账户后再记录资金转移。",
            }, record)
            return None
        with closing(sqlite3.connect(self.db.DBname)) as conn:
            accounts = assets.list_accounts(conn)
            account = assets.get_account(conn, self.account_number)
        code = assets.currency(account["CurrencyType"])
        try:
            kind, captures = self.rules.match(text)
            fields = normalize_fields(captures, code) if kind else {}
            if kind == "debit" and not {"time", "merchant", "amount"} <= fields.keys():
                kind = None
        except (ValueError, TimeoutError):
            kind, fields = None, {}
        if kind is None:
            assessment = record.get("assessment") or self._call("process", {
                **mail, "mail_type": "unmatched", "account_number": self.account_number,
                "fields": {}, "accounts": [], "refund_candidates": [],
            })
            if assessment.get("action") not in {"generate_rule", "reminder", "review", "ignore"}:
                raise ValueError("Unmatched mail may not authorize financial posting")
            # Persist the decision so retrying a failed notice does not call the model again.
            record["assessment"] = assessment
            self._update(msgid, record)
            if assessment["action"] != "generate_rule":
                self._finish_nonfinancial(mail, assessment, record)
                return None
            current = self.rules.load()
            from runtime_settings import server_data_path
            examples = cached_examples(server_data_path("initialization", "ABK_INITIALIZATION_DIR"),
                                       self.sender, msgid, self.rules)
            proposal = generate_checked(lambda payload: self._call("generate", payload), mail, self.rules,
                                        examples, code, record, lambda value: self._update(msgid, value))
            record["proposal"] = proposal
            self._update(msgid, record)
            if proposal.get("decision") == "ignore":
                self._finish_nonfinancial(mail, {"action": "ignore"}, record)
                return None
            if proposal.get("decision") != "rule":
                decision = {"action": "review", "title": "银行邮件待确认",
                            "content": proposal.get("reason") or "暂时无法识别邮件格式，请核对。"}
                self._finish_nonfinancial(mail, decision, record)
                return None
            # Validate values before persisting the candidate regex.
            normalize_fields(proposal.get("expected", {}), code)
            kind, captures = self.rules.accept(proposal, text, current)
            fields = normalize_fields(captures, code)
            record.pop("proposal", None)
        if kind == "debit":
            if fields["currency"] != code or code not in assets.CURRENCY_NUMBERS:
                raise ValueError("Debit currency needs confirmed settlement before using the existing billing flow")
            twin = self._posted_another_way(msgid, fields)
            if twin is not None:
                self._done(msgid)
                record.update(status="already_recorded", twin=twin, retry_at=0, attempts=0)
                self._update(msgid, record)
                print(f"Bank mail {msgid}: already posted as #{twin} from the other Gmail connection")
                return None
            receipt = self._settle_receipt(msgid, fields, code)
            if receipt is not None:
                record.update(status="receipt_merged" if receipt.get("merged") else "already_recorded",
                              receipt=receipt["DealingNumber"], retry_at=0, attempts=0)
                self._update(msgid, record)
                print(f"Bank mail {msgid}: debit belongs to receipt bill #{receipt['DealingNumber']}"
                      + (" (account added)" if receipt.get("merged") else ""))
                if (receipt.get("balance_sync") or {}).get("reason") == "credit_limit_exceeded":
                    self._warn_over_limit(mail, fields)
                return None
            # The caller classifies and writes the bill, then reports debit_written or debit_failed. The try counted
            # in process() and its wait stand until then, so a failure there cannot repeat every round.
            record.update(status="debit", fields=fields)
            self._update(msgid, record)
            return {"text": body, "fields": fields, "bank_name": self.rules.bank_name}
        with closing(sqlite3.connect(self.db.DBname)) as conn:
            candidates = assets._dict_rows(conn.execute("""SELECT DealingNumber,ShopName,price,ISOtime,msgid
                FROM DealingData WHERE AccountNumber=? AND msgid IS NOT NULL ORDER BY ISOtime DESC LIMIT 100""", (self.account_number,)))
        decision = record.get("decision") or self._call("process", {**mail, "mail_type": kind,
            "account_number": self.account_number, "fields": fields, "accounts": accounts, "refund_candidates": candidates})
        record.update(decision=decision, fields=fields, mail_type=kind)
        self._update(msgid, record)
        if decision["action"] in {"review", "reminder", "ignore"}:
            self._finish_nonfinancial(mail, decision, record)
        else:
            try:
                with closing(sqlite3.connect(self.db.DBname, timeout=10)) as conn:
                    with conn:
                        conn.execute("BEGIN IMMEDIATE")
                        result = apply_bank_action(conn, msgid, self.account_number, kind, fields, decision, text)
                        conn.execute("INSERT INTO DoneList (MsgID) SELECT ? WHERE NOT EXISTS (SELECT 1 FROM DoneList WHERE MsgID=?)", (msgid, msgid))
                record.update(status="posted", result=result, retry_at=0)
            except assets.AssetError as error:
                review = {"title": "银行交易待确认", "content": decision["reason"] + "\n处理已暂停：" + str(error)}
                self._notice(mail, review, True)
                record.update(status="review", error=str(error), retry_at=0)
        self._update(msgid, record)
        print(f"Bank mail {msgid}: {kind} -> {record['status']}")
        return None
