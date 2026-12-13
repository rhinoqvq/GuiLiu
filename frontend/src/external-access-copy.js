import { runtimeText } from './runtime-settings-copy.js';

// [zh, ja, en]. Loading and error states reuse the runtime settings wording: both read and write the same settings file.
const copy = {
  title: ['外部 AI 访问', '外部 AI アクセス', 'External AI access'],
  enable: ['允许外部 AI 读取', '外部 AI の読み取りを許可', 'Allow external AI to read'],
  scope: ['开启后，本机通过 MCP 连接的 AI 助手可以只读查看账单和商品明细、消费汇总、账户余额、净资产和资产历史、收入、财务计划和用户画像。不包括邮件正文、小票原文、密钥和对话记录。这些数据会经由该 AI 助手发送给它使用的模型服务商。',
    'オンにすると、このパソコンで MCP 経由で接続した AI アシスタントが、取引と商品明細、支出の集計、口座残高、純資産と資産の推移、収入、資金計画、ユーザープロフィールを読み取り専用で参照できます。メール本文、レシートの原文、認証キー、会話履歴は含まれません。これらのデータは、その AI アシスタントを通じて、アシスタントが利用するモデルの提供元に送信されます。',
    'When on, AI assistants on this computer that connect over MCP can view, read-only, your transactions and their line items, spending summaries, account balances, net worth and asset history, income, financial plans and user profile. Mail bodies, receipt text, keys and chat history are not included. The assistant sends this data to the model provider it uses.'],
  connect: ['连接命令：', '接続コマンド：', 'Connect with: '],
  // A placeholder, never a real local path: the folder differs on every computer.
  command: ['<GUILIU 安装目录>/launch.py mcp', '<GUILIU のインストール先>/launch.py mcp', '<GUILIU install folder>/launch.py mcp'],
  // 422 here mostly means a backend from before this switch; its own reason follows the sentence.
  invalid: ['后端拒绝了这次修改。', 'バックエンドがこの変更を拒否しました。', 'The backend rejected this change.'],
};
export const externalAccessText = (language, key) => copy[key]?.[{ zh: 0, ja: 1, en: 2 }[language] ?? 0] ?? runtimeText(language, key);
