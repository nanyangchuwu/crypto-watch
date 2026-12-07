# Altare 部署 · 加密机会监控

一台免费云主机跑 `watch.py`：每 5 分钟拉 gate.io 现货日线 + 永续资金费率，
算 20/30/90 窗口集成动量与 carry 年化，**只在状态变化时推送**（翻仓/carry 跨门槛/深度超跌）。

## 前置

- 一个 GitHub 账号（Altare 从 GitHub 仓库部署）
- 手机装 **ntfy** App（免费），订阅一个只有你知道的频道名，如 `yg-crypto-8f3k`

## 部署五步（全程浏览器）

1. **把本目录推到 GitHub**：
   ```bash
   cd crypto-re/altare
   git init && git add -A && git commit -m "crypto watch for altare"
   # 在 GitHub 建一个空仓库（名字如 crypto-watch），然后：
   git remote add origin https://github.com/<你的用户名>/crypto-watch.git
   git push -u origin main
   ```

2. **Altare 控制台**（console.altare.gg，你已注册好）→ **应用 → 创建应用** →
   选 **GitHub 仓库** → 关联 `crypto-watch`。

3. **构建与运行**：运行时会自动识别 Python + requirements.txt，保持默认。
   区域选**非美国**（法兰克福/伦敦/新加坡任一，美国 IP 会被 gate.io 拦）。
   规格默认最小档即可（程序实测峰值内存 78MB）。

4. **环境变量**（部署完成后，在应用的「变量/Settings」里加）：
   | 变量 | 值 | 说明 |
   |---|---|---|
   | `NTFY_TOPIC` | 你的频道名 | 手机推送 |
   | `CW_PAIRS` | `BTC_USDT,ETH_USDT` | 监控标的，逗号分隔 |
   | `CW_CARRY_MIN` | `5.0` | 费率年化门槛（%） |
   | `CW_INTERVAL` | `300` | 轮询秒数 |
   | `WEBHOOK_URL` | （可选） | 钉钉/飞书机器人地址 |

5. **加常驻进程**：应用页 → **Processes（进程）→ Add a process**：
   - 名字：`watcher`
   - 命令：`python watch.py --loop --quiet`
   
   保存后它 7×24 运行，挂了自动重启。想先验证一次，可在 **Jobs** 里加一个
   Command job 跑 `python watch.py --once`（或点 Run by hand），日志应出现：
   ```
   BTC_USDT 空 票数 0% 价 47,160 30日 -41.2% 距MA200 -33.5% 费率年化 +1.49%
   ```

## 验收

- 首次运行只建基线不告警；之后 BTC/ETH 收盘上穿/下穿 20/30/90 日线的过半数时，
  ntfy 会推【动量翻仓】；费率年化上穿/下穿 5% 推【carry 可上/该撤】。
- 日志在应用 **Logs** 页（免费档保留 3 天）。

## 注意事项

- **重新部署会重置 `state/` 目录**（状态基线丢一次，重启后自动重建，不会误报）。
- 免费档 cron 最短 5 分钟，与默认 `CW_INTERVAL=300` 一致；想更快响应就改 `CW_INTERVAL=120`。
- 美股轮动（每 42 个交易日一次）以后加在这里：新建一个 Command job 即可，同仓库放脚本。

## 文件

- `watch.py` 监控主程序（自包含，仅依赖 pandas）
- `requirements.txt` 依赖
- `state/` 运行时生成（paper/alerts.jsonl 告警历史、paper/state.json 基线）
