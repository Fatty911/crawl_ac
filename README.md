# crawl_ac

一个面向实际选购的中国空调多源数据管线：按品牌热度抓取太平洋电脑网、按热度抓取
ZOL、按 15 日销量抓取京东，进行跨来源身份去重和证据合并，只把满足严格准入条件
的型号参数发布到 GitHub Pages。

站点域名：`https://ac.jiucai.eu.org`

## 覆盖品牌（config/brands.json）

格力、美的、海尔、奥克斯、TCL、海信、科龙、长虹、华凌、小米（中国空调市场前10，
太平洋电脑网均有对应品牌页）。

## 核心参数

每条记录包含：匹数、类型（壁挂/立柜）、冷暖、变频/定频、能效等级、APF、制冷量/功率、
制热量/功率、循环风量、内机/外机噪音、扫风方式、制冷剂、尺寸、重量、上市时间、
操控方式、价格，以及两个选购关键硬件参数：

- **节流装置**（`throttle_type`：电子膨胀阀/毛细管/未知）
- **外机铜管排数**（`coil_rows`：单排/1.6排/双排/未知）

后两项参数库不提供（实测太平洋/ZOL/京东参数表均无），由 `scripts/ai_extract_hardware.py`
联网查证提取（要求证据 URL，查不到标"未知"，fail closed）。

## 发布准入

Pages 中的每条数据都必须同时满足：

- 空调类型为壁挂式或立柜式（中央空调/移动空调拒绝）；
- 变频（定频拒绝）；
- APF 达分档及格线：壁挂式 ≥5.0（优选 ≥5.3）、立柜式 ≥4.2（优选 ≥4.5），
  未知 APF fail closed。

节流装置/铜管排数非硬门槛，但每条发布记录必须带这两个字段（未知允许，
前端标注并可筛选）。未知值 fail closed。

## 代理架构（机场节点持续切换）

- `scripts/setup_proxy_runtime.py`：解析 `PROXY_SUBSCRIPTIONS` secret（机场订阅），
  启动 mihomo，注入本地代理环境变量；
- `scripts/node_rotator.py`：每次请求前通过 mihomo API 显式切换节点
  （`PUT /proxies/PROXY`），round-robin + 运行时黑名单（被风控/503/checking 的
  节点本次运行内禁用并记入 `crawl_state/proxy_blacklist.json`，下次重新探测）；
- 规则 `GEOIP,LAN,DIRECT + MATCH,PROXY`：中国站点一律走代理，绝不 DIRECT 绕过。

## 发布与补缺

CNB 每月 3 日、18 日跑常规增量，其余日期只补已识别的型号缺口。手动 api_trigger 可传 AC_MODE=gaps。共享代理选择器下各源串行采集，常规增量整轮采集上限 4200 秒，补缺 720 秒。每个源每小时最多尝试 24 个定向目标。详情为空或限流会记下失败原因与重试时间，成功写入详情后才推进完成状态。受阻或代理不可用时不直连。

正式产物逐份检查 50 条下限，含厂商源。两个京东入口分别验收，合并后计为同一独立来源。补缺前后按具体型号、来源及唯一归属的商品链接对比。没有新增有效链接、参数或撤销凭据的补缺轮次不更新发布包。苏宁商品编号与链接冲突时，隔离记录随发布包保留。防缩水检查只允许撤销对应的错误关联，仍保护原型号及其余来源。

型号保留 @、+ 变体、明确的套机代号和连写的 B1。B2、B3 机型的 APF 可能不同，独立核验。旧版合并过度的记录按原商品链接及仓内原始快照拆分，各变体分别验证。检查迁移记录中的 eligible 与 unverified 可追溯来源。相同型号不同来源的每项参数均保留原文与链接。硬性字段有分歧且无同款官网证据裁决时不接纳新候选。冲突涉及已发布型号时，整轮停止发布，诊断信息写入 rejected.json。历史合格型号和每款已核实来源受防缩水检查保护。

硬件冲突、无法定位型号或缺证时显示未知。可在 CNB 手动触发常规增量时传 AC_HARDWARE_ENRICH=true。此模式需要已配置的免费 OpenCode 提供方，在代理下读取受支持的证据链接，要求返回可在原文定位且包含完整型号和明确用料的逐字段引文。每次最多 24 款、600 秒，不自动切换收费通道。GitHub Hardware Enrich 只生成待查报告。

## 本地开发

使用 Python 3.12、Node.js 与 Git。完整测试包括 Linux 文件描述符和符号链接检查，请在 Linux 验证。

~~~bash
python -m pip install -r requirements.txt pytest
python -m pytest tests/ -v
python scripts/download_verified_release.py --repo Fatty911/crawl_ac --no-legacy --dir data/work/release
python scripts/prepare_cnb_pages.py --archive data/work/release/verified-site.zip --manifest data/work/release/manifest.json --site data/work/previous --baseline-only
python scripts/preserve_publish_baseline.py --rebuild --baseline data/work/previous/data/latest.json --cache crawl_state/hardware_cache.json --output data/work/current.json
python scripts/verify_publish_superset.py --baseline data/work/previous/data/latest.json --candidate data/work/current.json
python scripts/audit_pages_payload.py --payload data/work/current.json --baseline data/work/previous/data/latest.json
python scripts/prepare_pages_payload.py --input data/work/current.json --docs-dir docs
python -m http.server 8000 --bind 127.0.0.1 --directory docs
~~~

在页面上可以按型号搜索、分组清空条件、比较参数来源和争议值、切换列及多级排序，并分别导出合格全集和当前筛选顺序的 CSV。未设定的区间不排除缺值，清空偏好不会放宽发布准入。

## 部署与验收

GitHub Rebuild verified AC catalogue 手动流程从最新完整不可变包重算，无需启动采集。旧包只能用于迁移。新包在校验基线与当前分支后以唯一 cnb-data 标签发布，随后触发指定版本部署。CNB 负责采集及其他镜像。部署后逐站核对清单、样式、页面脚本、数据和筛选配置的文件长度和摘要，并用浏览器翻页检查实际命中的型号。历史发布资料可能缺少实测时间，不能将发布时刻当作商品当前库存或价格的保证。

### 代码与站点分别核验

CNB 在 main 推送时先测试，再检查 GitLab。只有安全上下文确实提供凭据时才尝试正常快进，缺少凭据时明确标记跳过。镜像是否追平以各平台回读的完整 main 提交为准。

当代码已一致但站点落后时，可通过 CNB 的 `api_trigger_mirrors` 事件单独追平站点。这个入口只读取 GitHub 最新完整的不可变发布包，核对主站文件摘要及准备部署的版本，按需更新 Cloudflare Pages 和 Codeberg Pages。它不采集商品、不调用 AI、不创建新数据版本，也不写回采集进度。Codeberg 必须使用已验证代理并基于远端 pages 正常提交，不强推。每个站点单独核验数据、配置与前端文件，任一失败均需处理。
