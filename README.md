# ai-life-scheduler

飞书多维表格（任务收集）→ 大模型排程 → 代码校验 → 写回飞书「生活安排」→ 同步苹果日历。GitHub Actions 每晚 19:00（北京时间）自动运行。

设计原则：**确定的事交给代码（作息、校验、回写），需要权衡的事交给 AI（把任务排进空档），AI 输出 JSON，代码校验后才写入。**

## 一、准备飞书（约 20 分钟）

1. 按之前设计建好两张表，**字段名一字不差**：
   - 任务收集：任务 / 板块 / 状态 / 截止日期 / 预计时长 / 优先级 / 已排入 / 备注
   - 生活安排：事项 / 开始时间 / 结束时间 / 类型 / 来源任务（关联到任务收集）/ 完成 / 备注
   - 「状态」选项需含：未开始 / 进行中 / 已完成。
2. 飞书开放平台 → 创建企业自建应用 → 拿到 App ID、App Secret → 权限管理里开通「查看、评论、编辑和管理多维表格」→ 发布版本。
3. 打开多维表格 → 右上角「…」→ 更多 → 添加文档应用 → 选你的应用（给编辑权限）。
4. 从多维表格网址取三个值：`/base/` 后面是 `BITABLE_APP_TOKEN`；切到每张表时网址里 `table=tbl...` 是该表的 `table_id`。

## 二、本地试跑

```bash
cd ai-life-scheduler
pip3 install -r requirements.txt
cp .env.example .env        # 然后用 VS Code 打开 .env 填写
python3 scheduler.py --dry-run --no-ai    # 只看计划，不写任何东西
python3 scheduler.py --dry-run            # 加上大模型
python3 scheduler.py --no-apple           # 真正写入飞书，先不同步日历
python3 scheduler.py                      # 全流程
```

## 三、苹果日历

1. iPhone「日历」App 新建一个 **iCloud** 日历，名字叫 `AI排程`（或在 `.env` 里改名）。
2. appleid.apple.com → 登录与安全 → App 专用密码 → 生成一个，填入 `APPLE_APP_PASSWORD`（**不是** Apple ID 登录密码）。
3. 每次运行会先清掉窗口内本系统创建的旧事件，再按飞书重写，所以飞书永远是唯一数据源。

## 四、GitHub Actions 每晚自动运行

1. 推送到 GitHub（`.env` 已在 `.gitignore`，**不会**被上传）。
2. 仓库 Settings → Secrets and variables → Actions → New repository secret，把 `.env` 里的 FEISHU_*、BITABLE_APP_TOKEN、*_TABLE_ID、AI_*、APPLE_* 逐个添加为 Secret。
3. （可选）Variables 里添加 `SLEEP_PLAN_START`。
4. Actions 页 → nightly-schedule → Run workflow，手动跑一次确认通过。

## 切换大模型

只改 `AI_BASE_URL`、`AI_API_KEY`、`AI_MODEL` 三项，见 `.env.example` 中的示例。

## 规则在哪改

`scheduler.py` 顶部「可调规则」和 `fixed_blocks()`（通勤、实习、餐点、跑步等固定事项）。法语进度表、秋招投递挑选这两块原系统里有，这个版本暂未包含，可按 `fixed_blocks()` 的方式加。
