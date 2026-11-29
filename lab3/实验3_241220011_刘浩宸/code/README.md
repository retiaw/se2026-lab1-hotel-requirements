# 泊岸酒店预订系统

在本目录运行命令。运行环境需要 Python 3.9 或更新版本、带 JSON 函数的 SQLite 3.35 或更新版本，以及系统时区数据 `Asia/Shanghai`。程序使用 Python 标准库。在 macOS 上以 Python 3.9.6、SQLite 3.54.0 跑通了下单、付款、前台入住及退房、退款重试等操作。

```sh
python3 --version
python3 -c 'import sqlite3; print("SQLite", sqlite3.sqlite_version); print(sqlite3.connect(":memory:").execute("SELECT json_valid(?)", ("{}",)).fetchone())'
python3 -m boan --help
python3 -m boan book --help
```

## 查房、下单与付款

以下命令可在同一终端依次执行。样例日期用上海时间计算，从两天后开始连住两晚。每次演示创建一个独立的数据库，避免占用上一次演示的房源。

```sh
DEMO_DIR=$(mktemp -d "${TMPDIR:-/tmp}/boan-demo.XXXXXX")
LAB_DB="$DEMO_DIR/boan.sqlite3"
export PYTHONPYCACHEPREFIX="$DEMO_DIR/bytecode"

boan() {
  python3 -m boan --db "$LAB_DB" "$@"
}

business_day() {
  python3 -c 'from datetime import datetime, timedelta; from zoneinfo import ZoneInfo; import sys; print(datetime.now(ZoneInfo("Asia/Shanghai")).date() + timedelta(days=int(sys.argv[1])))' "$1"
}

json_field() {
  python3 -c '
import json
import sys

value = json.load(sys.stdin)
for key in sys.argv[1].split("."):
    value = value[key]
print(value)
' "$1"
}

python3 -m compileall -q boan
boan init
boan demo-data

CHECK_IN=$(business_day 2)
CHECK_OUT=$(business_day 4)
boan search 南京 --check-in "$CHECK_IN" --check-out "$CHECK_OUT"
QUOTE=$(boan quote bay-king --check-in "$CHECK_IN" --check-out "$CHECK_OUT")
printf '%s\n' "$QUOTE"
QUOTE_TOKEN=$(printf '%s\n' "$QUOTE" | json_field token)

GUEST_TOKEN=$(BOAN_PASSWORD=Demo2026 boan login 13800000001 --token-only)
BOOKED=$(boan --token "$GUEST_TOKEN" book bay-king \
  --check-in "$CHECK_IN" --check-out "$CHECK_OUT" --guest 周禾 \
  --quote-token "$QUOTE_TOKEN" --key demo-book)
ORDER_ID=$(printf '%s\n' "$BOOKED" | json_field id)
BOOKED_VERSION=$(printf '%s\n' "$BOOKED" | json_field version)
printf '%s\n' "$BOOKED"

PAID=$(boan --token "$GUEST_TOKEN" pay "$ORDER_ID" \
  --version "$BOOKED_VERSION" --key demo-pay)
PAID_VERSION=$(printf '%s\n' "$PAID" | json_field version)
printf '%s\n' "$PAID"
boan --token "$GUEST_TOKEN" orders
```

报价列出每晚单价、小计、余量和总额。订单从 `pending` 变为 `confirmed`，订单号保持一致，版本从 1 增至 2。用原订单版本、幂等键和参数重试同一付款，程序返回第一次付款的结果。命令参数中的价格以元输入，JSON 中的金额以分记录。

样例酒店 ID 为 `bay`，大床房 ID 为 `bay-king`，有 301、302 两间。双床房 ID 为 `bay-twin`，有 401、402 两间。样例账号共用离线口令 `Demo2026`。

| 手机号 | 角色 |
| --- | --- |
| 13800000001、13800000002 | 顾客 |
| 13800000003 | 酒店前台 |
| 13800000004 | 酒店管理员 |
| 13800000005 | 平台管理员 |

不带 `BOAN_PASSWORD` 时，`login` 和 `verify` 在终端提示输入密码。`boan shell` 可连续输入子命令，登录后会在同一会话保存令牌。单条命令可用 `--token` 或 `BOAN_TOKEN` 传递令牌。

## 入住、退房与房间整备

对已确认的订单，在约定入住日 14:00 起可办理入住，且须早于订单详情中的 `arrival_deadline`。继续使用上面的预订时，在该时段执行以下命令。办理时按实际分配的房间逐个传入 `--room`，按人工核验证件后的名单逐人传入 `--verified-guest`。

```sh
DESK_TOKEN=$(BOAN_PASSWORD=Demo2026 boan login 13800000003 --token-only)
boan --token "$DESK_TOKEN" rooms bay
STAY=$(boan --token "$DESK_TOKEN" check-in "$ORDER_ID" \
  --version "$PAID_VERSION" --key demo-arrival --room 301 --verified-guest 周禾)
STAY_VERSION=$(printf '%s\n' "$STAY" | json_field version)
SETTLEMENT=$(boan --token "$DESK_TOKEN" checkout-preview "$ORDER_ID")
printf '%s\n' "$SETTLEMENT"
SETTLEMENT_TOKEN=$(printf '%s\n' "$SETTLEMENT" | json_field settlement_token)
boan --token "$DESK_TOKEN" checkout "$ORDER_ID" \
  --version "$STAY_VERSION" --key demo-checkout \
  --settlement-token "$SETTLEMENT_TOKEN" --confirm

MANAGER_TOKEN=$(BOAN_PASSWORD=Demo2026 boan login 13800000004 --token-only)
boan --token "$MANAGER_TOKEN" mark-room bay 301 ready
```

费用经顾客确认后再使用 `--confirm`。若结算内容变化，重新试算并确认。退房后 301 进入 `dirty`，上例最后一步代表管理员确认整备完成。想当天体验入住，可在 14:00 后重新运行完整演示，将两个日期改成 `business_day 0` 和 `business_day 2`。

## 取消与退款重试

使用前面刚创建并付款的未来订单可直接体验取消。在执行入住之前运行下列命令。

```sh
CANCELLED=$(boan --token "$GUEST_TOKEN" cancel "$ORDER_ID" \
  --version "$PAID_VERSION" --key demo-cancel)
REFUND_ID=$(printf '%s\n' "$CANCELLED" | json_field refund.id)
PLATFORM_TOKEN=$(BOAN_PASSWORD=Demo2026 boan login 13800000005 --token-only)
boan --token "$PLATFORM_TOKEN" retry-refund "$REFUND_ID" --simulate-failure
boan --token "$PLATFORM_TOKEN" retry-refund "$REFUND_ID"
boan --token "$GUEST_TOKEN" refunds "$ORDER_ID"
```

首轮模拟失败后仍保留同一退款事项的冻结额度，重试成功后该事项变为 `refunded`。提前离店产生的退款也可按同一入口处理。

## 支付超时

另开一个未支付的预订，保留待支付状态，等到 `pay_deadline` 后运行到期任务。任务也会识别已经达到最晚到店时间的已确认订单。

```sh
LATE_START=$(business_day 6)
LATE_END=$(business_day 7)
LATE_QUOTE=$(boan quote bay-king --check-in "$LATE_START" --check-out "$LATE_END")
LATE_TOKEN=$(printf '%s\n' "$LATE_QUOTE" | json_field token)
PENDING=$(boan --token "$GUEST_TOKEN" book bay-king \
  --check-in "$LATE_START" --check-out "$LATE_END" --guest 周禾 \
  --quote-token "$LATE_TOKEN" --key demo-timeout)
PENDING_ID=$(printf '%s\n' "$PENDING" | json_field id)
printf '%s\n' "$PENDING" | json_field pay_deadline
```

到达输出的截止时间后执行以下命令。

```sh
boan expire
boan --token "$GUEST_TOKEN" order "$PENDING_ID"
```

到期后 `expire` 的 `expired` 中会列出订单号，订单状态为 `cancelled`，占用释放。自动验证用可控时钟覆盖截止边界，无需等候实际时间。

```sh
python3 -m unittest discover -s tests -v
```

实现代码的格式和静态检查使用 Pyink 24.10.1、Pylint 3.3.9。安装这两个开发工具后可运行以下命令。

```sh
pyink --check --target-version py39 --line-length 80 boan tests
pylint --persistent=no --disable=R,missing-function-docstring \
  --enable=cyclic-import --max-line-length=80 boan tests/test_workflows.py
```

## 数据与实现范围

程序默认使用当前目录的 `boan.sqlite3`，可用 `--db` 或环境变量 `BOAN_DB` 指定路径。上面的演示数据放在 `$LAB_DB`。系统按终端子命令、领域服务和 SQLite 存储分层，付款与退款使用本地模拟流程。实验二中浏览器页面、远程数据库、真实短信和支付接口属于后续实现范围。
