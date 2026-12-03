# BTC 定时回踩策略

[OKX Periodic Strategy](https://github.com/allenedu/oke_auto_trade/actions/workflows/okx-periodic-strategy.yml) 每半小时读取 BTC-USDT 永续合约公开行情，在 Summary 输出训练和样本外收益、最大回撤及本轮信号。可以在 Actions 手动运行，也可以用 `python3 periodic_okx_strategy.py` 生成报告。

策略只做多。价格相对短期均价回落，同时仍在 96 根 K 线的平均价格之上时，才考虑开仓。训练阶段从 12 组参数中筛选扣费后收益最高且符合回撤和交易次数要求的一组。随后用独立数据检验，只有检验收益为正、至少完成两次交易、最大回撤不超过 8% 才允许开仓。回测以信号后一根 K 线的开盘价模拟成交，每边计入 0.15% 的成本估算，未计资金费或强平。

程序在持仓期间按 30 分钟收盘价检查 1.5% 止盈、2% 止损及约 24 小时持仓时限。成交价取决于实际委托执行，止损价格和最大亏损无法保证。

| 运行命令 | 用途 |
| --- | --- |
| `python3 periodic_okx_strategy.py` | 历史评估和最新公开行情信号 |
| `python3 periodic_okx_strategy.py --demo-contracts 张数` | 自动提交欧易模拟盘委托 |
| `python3 periodic_okx_strategy.py --live-contracts 张数` | 自动提交欧易实盘委托 |

下单入口沿用项目的欧易 API 凭证和双向持仓模式。请在 `config.json` 中配置对应环境的凭证，用符合欧易合约最小下单量和步长的张数运行。需要代理时，在运行环境中设置代理变量。该进程按实际成交更新本地持仓，欧易仓位和本地记录不一致时暂停下单。同一个账户的 BTC 永续仓位应由同一进程管理。

GitHub 定时任务只生成报告。模拟盘和实盘入口需要进程持续在线，账户和订单状态保存在本机 `temp/periodic-demo` 或 `temp/periodic-live` 中。

需要按实时盘口增、撤、改限价委托时，使用[实时委托管理入口](adaptive-okx-orders.md)。
