# readingnotes

把微信读书书摘自动转成 Anki 闪卡，存入 CSV，供后续导入或复习。

## 工作流

```
微信读书 → 复制全量书摘 → inbox/weread_raw.txt → python scripts/parse_highlights.py all → data/cards_master.csv
```

1. 在微信读书里复制全部书摘，**直接覆盖**粘贴到 `inbox/weread_raw.txt`（不需要只粘贴新增的，程序会自动跳过已处理的摘录）
2. 运行脚本，新摘录被送给 LLM 生成问答卡
3. 去重后写入 `data/cards_master.csv`

## 快速开始

```bash
# 使用 Claude Code（无需额外 API 费用，需已安装并登录 Claude Code）
python scripts/parse_highlights.py all --provider claude-cli

# 或指定书名和牌组
python scripts/parse_highlights.py all --provider claude-cli --source "穷查理宝典" --deck "Reading"
```

## 去重机制

- **主键**：每条原始摘录文本的 MD5（`highlight_hash`），与 LLM 生成的措辞无关
- 同一条摘录无论 LLM 这次还是下次怎么改写，都只生成一张卡片
- `cards_master.csv` 里同时保留内容 hash（`hash`）作为兜底

## 文件结构

```
inbox/
  weread_raw.txt          # 粘贴微信读书书摘到这里（直接覆盖）
data/
  cards_master.csv        # 主库，所有已生成的闪卡
  new_cards.csv           # 本次生成的卡片（中间文件）
scripts/
  parse_highlights.py     # 主脚本
tests/
  fixtures/weread_raw.txt # 测试用书摘样本
  test_parse.py           # 单元测试
```

## 参数说明

| 参数 | 默认值 | 说明 |
|------|--------|------|
| `action` | `all` | `generate` 只生成、`append` 只合并、`all` 两步都做 |
| `--provider` | `openai` | `claude-cli`（推荐）/ `claude-sdk` / `openai` |
| `--source` | `WeRead` | 书名，用于去重 key，同一本书多次导入时要保持一致 |
| `--deck` | `Reading` | Anki 牌组名 |
| `--batch-size` | `20` | 每次送给 LLM 的摘录数量 |
| `--claude-model` | 空（用默认） | 传给 `claude --model` 的模型名 |
| `--raw` | `inbox/weread_raw.txt` | 输入文件路径 |

## LLM 后端

### claude-cli（推荐，零额外成本）

复用已登录的 Claude Code，在 Windows 上自动探测 VS Code 扩展目录里的 `claude.exe`，无需配置。

```bash
python scripts/parse_highlights.py all --provider claude-cli
```

### claude-sdk

需要 `ANTHROPIC_API_KEY` 环境变量和 `pip install anthropic`。

### openai

需要 `OPENAI_API_KEY` 环境变量，默认使用 `gpt-4.1-mini`。

## 测试

```bash
python -m unittest discover -s tests -v
```

覆盖：文本解析、hash 稳定性、JSON 解析（含 Claude Code CLI 输出格式）、去重逻辑。
