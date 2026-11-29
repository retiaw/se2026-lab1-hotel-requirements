"""Chinese terminal interface for the 泊岸 hotel booking application."""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import getpass
import json
import os
import pathlib
import re
import shlex
import sqlite3
import sys
from collections.abc import Callable, Sequence

from boan import booking
from boan import catalog
from boan import db
from boan import operations


@dataclasses.dataclass
class _Session:
    """Local state reused by commands in the same interactive session."""

    store: db.Store
    token: str | None
    interactive: bool = False


@dataclasses.dataclass(frozen=True)
class _Context:
    """Arguments resolved before a service operation is dispatched."""

    session: _Session
    identity: db.Identity
    _actor: db.Actor | None

    @property
    def store(self) -> db.Store:
        """Return the database selected at startup."""
        return self.session.store

    @property
    def actor(self) -> db.Actor:
        """Return the authenticated actor for a protected command."""
        if self._actor is None:
            raise db.DomainError("请先登录，或提供会话令牌")
        return self._actor

    @property
    def token(self) -> str:
        """Return the token accompanying the authenticated actor."""
        if not self.session.token:
            raise db.DomainError("请先登录，或提供会话令牌")
        return self.session.token


class _ShellExit(Exception):
    """Carry a parser exit status without closing the interactive session."""

    def __init__(self, status: int):
        super().__init__(status)
        self.status = status


class _Parser(argparse.ArgumentParser):
    """Argument parser shared by single commands and the interactive session."""

    def exit(self, status: int = 0, message: str | None = None) -> None:
        if message:
            self._print_message(message, sys.stderr)
        raise _ShellExit(status)

    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        self.exit(2, f"参数错误：{message}\n")


_Handler = Callable[[_Context, argparse.Namespace], object]


def _nonnegative(value: str) -> int:
    try:
        number = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("需要整数") from error
    if number < 0:
        raise argparse.ArgumentTypeError("需要非负整数")
    return number


def _positive(value: str) -> int:
    number = _nonnegative(value)
    if not number:
        raise argparse.ArgumentTypeError("需要正整数")
    return number


def _money(value: str) -> int:
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]{1,2})?", value):
        raise argparse.ArgumentTypeError("金额以元输入，最多两位小数")
    yuan, _, fraction = value.partition(".")
    return int(yuan) * 100 + int(fraction.ljust(2, "0"))


def _day(value: str) -> str:
    try:
        return datetime.date.fromisoformat(value).isoformat()
    except ValueError as error:
        raise argparse.ArgumentTypeError("日期须使用 YYYY-MM-DD") from error


def _clock(value: str) -> str:
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
        raise argparse.ArgumentTypeError("时刻须使用 HH:MM")
    return value


def _instant(value: str) -> datetime.datetime:
    try:
        if "T" not in value:
            raise ValueError(value)
        return datetime.datetime.fromisoformat(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(
            "时间须使用 YYYY-MM-DDTHH:MM[:SS][+08:00]"
        ) from error


def _password() -> str:
    password = os.environ.get("BOAN_PASSWORD")
    if password is not None:
        return password
    if not sys.stdin.isatty():
        raise db.DomainError("当前没有可读终端，请通过 BOAN_PASSWORD 提供密码")
    return getpass.getpass("密码：")


def _command(
    subparsers,
    name: str,
    help_text: str,
    handler: _Handler,
    *,
    public: bool = False,
) -> _Parser:
    parser = subparsers.add_parser(
        name, help=help_text, description=help_text, allow_abbrev=False
    )
    parser.set_defaults(handler=handler, public=public)
    return parser


def _stay(parser: _Parser, *, changing: bool = False) -> None:
    parser.add_argument("--check-in", required=True, type=_day, help="入住日期")
    parser.add_argument(
        "--check-out", required=True, type=_day, help="离店日期"
    )
    rooms_help = "与原订单一致的间数" if changing else "同房型间数"
    parser.add_argument("--rooms", type=_positive, default=1, help=rooms_help)


def _period(parser: _Parser) -> None:
    parser.add_argument(
        "--start", required=True, type=_day, help="区间起始日期"
    )
    parser.add_argument(
        "--end", required=True, type=_day, help="区间终点，当天不计入"
    )


def _request(parser: _Parser, *, version: bool = True) -> None:
    if version:
        parser.add_argument(
            "--version", required=True, type=_positive, help="当前订单版本"
        )
    parser.add_argument("--key", required=True, help="本次操作的幂等键")


def _hotel(parser: _Parser) -> None:
    parser.add_argument("hotel_id", metavar="酒店ID")


def _room_type(parser: _Parser) -> None:
    parser.add_argument("room_type_id", metavar="房型ID")


def _order(parser: _Parser) -> None:
    parser.add_argument("order_id", metavar="订单ID")


def _guest_names(parser: _Parser) -> None:
    parser.add_argument(
        "--guest",
        dest="guests",
        action="append",
        required=True,
        help="入住人姓名，逐人重复填写",
    )


def _confirm_quote(parser: _Parser) -> None:
    parser.add_argument("--quote-token", required=True, help="确认的报价令牌")


def _add_identity_commands(subparsers) -> None:
    _command(subparsers, "init", "初始化数据库", _init, public=True)
    _command(
        subparsers, "demo-data", "写入可离线操作的样例数据", _seed, public=True
    )
    register = _command(
        subparsers, "register", "注册顾客账号", _register, public=True
    )
    register.add_argument("phone", metavar="手机号")
    login = _command(
        subparsers, "login", "登录并取得会话令牌", _login, public=True
    )
    login.add_argument("phone", metavar="手机号")
    login.add_argument("--token-only", action="store_true", help="仅输出令牌")
    _command(subparsers, "logout", "退出当前会话", _logout)
    _command(subparsers, "verify", "重新输入密码，验证敏感操作", _verify)
    _command(subparsers, "whoami", "查看当前会话的用户与权限", _whoami)


def _add_search_commands(subparsers) -> None:
    search = _command(
        subparsers, "search", "按日期和条件检索可售房型", _search, public=True
    )
    search.add_argument("city", metavar="城市")
    _stay(search)
    search.add_argument("--guests", type=_positive, default=1, help="入住人数")
    search.add_argument("--hotel-id", help="限定酒店")
    search.add_argument("--room-type", help="限定房型 ID")
    search.add_argument("--bed-type", help="匹配床型")
    search.add_argument("--min-total", type=_money, help="总价下限（元）")
    search.add_argument("--max-total", type=_money, help="总价上限（元）")
    search.add_argument(
        "--stars", type=_positive, choices=range(1, 6), help="星级"
    )
    search.add_argument(
        "--facility", action="append", default=[], help="要求的设施，可重复填写"
    )
    search.add_argument("--page", type=_positive, default=1, help="页号")
    search.add_argument(
        "--page-size", type=_positive, default=20, help="每页条数"
    )
    search.add_argument("--descending", action="store_true", help="按总价降序")

    quote = _command(
        subparsers, "quote", "取得逐晚报价与确认令牌", _quote, public=True
    )
    _room_type(quote)
    _stay(quote)
    quote.add_argument("--guests", type=_positive, default=1, help="入住人数")


def _add_booking_commands(subparsers) -> None:
    create = _command(subparsers, "book", "确认报价并创建待支付订单", _book)
    _room_type(create)
    _stay(create)
    _guest_names(create)
    _confirm_quote(create)
    _request(create, version=False)
    create.add_argument(
        "--allow-repeat", action="store_true", help="确认以新的意图另订一单"
    )

    _command(subparsers, "orders", "查看权限范围内的订单", _orders)
    detail = _command(subparsers, "order", "查看订单、快照与履约状态", _detail)
    _order(detail)

    pay = _command(subparsers, "pay", "模拟支付待支付订单", _pay)
    _order(pay)
    _request(pay)

    change_quote = _command(
        subparsers, "change-quote", "试算改单报价", _change_quote
    )
    _order(change_quote)
    _stay(change_quote, changing=True)
    change_quote.add_argument("--room-type", help="同店替换房型的 ID")
    change_quote.add_argument(
        "--guests", type=_positive, default=1, help="改单后的入住人数"
    )

    change = _command(
        subparsers,
        "change",
        "按确认的报价调整日期、房型和入住人，保留原间数",
        _change,
    )
    _order(change)
    _stay(change, changing=True)
    change.add_argument("--room-type", help="报价中所确认的替换房型 ID")
    _guest_names(change)
    _confirm_quote(change)
    _request(change)

    correct = _command(subparsers, "correct-guests", "更正入住人姓名", _correct)
    _order(correct)
    _request(correct)
    _guest_names(correct)

    cancel = _command(subparsers, "cancel", "按订单快照规则取消订单", _cancel)
    _order(cancel)
    _request(cancel)


def _add_catalog_commands(subparsers) -> None:
    hotel = _command(subparsers, "save-hotel", "保存酒店资料", _save_hotel)
    _hotel(hotel)
    hotel.add_argument("--name", required=True, help="酒店名称")
    hotel.add_argument("--city", required=True, help="城市")
    hotel.add_argument("--address", required=True, help="详细地址")
    hotel.add_argument(
        "--stars", type=_positive, choices=range(1, 6), default=3, help="星级"
    )
    hotel.add_argument(
        "--facility", action="append", default=[], help="设施名称，可重复填写"
    )
    hotel.add_argument(
        "--arrival-time",
        type=_clock,
        default="14:00",
        help="最早办理入住的时刻",
    )
    hotel.add_argument(
        "--departure-time", type=_clock, default="12:00", help="退房时刻"
    )
    hotel.add_argument(
        "--arrival-cutoff",
        type=_clock,
        default="00:00",
        help="常规最晚到店时刻",
    )

    submit = _command(
        subparsers, "submit-hotel", "提交酒店资料审核", _submit_hotel
    )
    _hotel(submit)
    review = _command(
        subparsers, "review-hotel", "通过、驳回或下架酒店", _review_hotel
    )
    _hotel(review)
    review.add_argument("status", choices=("approved", "rejected", "delisted"))
    review.add_argument("--reason", required=True, help="审核依据")

    room_type = _command(
        subparsers, "save-room-type", "保存房型资料", _save_room_type
    )
    _room_type(room_type)
    room_type.add_argument("--hotel-id", required=True, help="所属酒店")
    room_type.add_argument("--name", required=True, help="房型名称")
    room_type.add_argument("--bed-type", required=True, help="床型")
    room_type.add_argument(
        "--guest-capacity",
        required=True,
        type=_positive,
        help="每间最大入住人数",
    )
    room_type.add_argument(
        "--base-price", required=True, type=_money, help="基础单价（元）"
    )

    room = _command(subparsers, "save-room", "登记实际客房", _save_room)
    room.add_argument("room_id", metavar="客房ID")
    room.add_argument("--room-type-id", required=True, help="所属房型")
    room.add_argument("--number", required=True, help="房号")

    day = _command(
        subparsers, "set-day", "调整某日库存、价格或停售标记", _set_day
    )
    _room_type(day)
    day.add_argument("day", type=_day, metavar="业务日期")
    day.add_argument("--capacity", type=_nonnegative, help="可经营容量")
    price = day.add_mutually_exclusive_group()
    price.add_argument("--price", type=_money, help="当晚单价（元）")
    price.add_argument(
        "--use-base-price",
        action="store_true",
        help="移除日期价，采用房型基础价",
    )
    day.add_argument(
        "--stopped",
        action=argparse.BooleanOptionalAction,
        help="标记当晚停售，--no-stopped 恢复",
    )

    stop = _command(subparsers, "set-stop", "设置整店或房型停售", _set_stop)
    _hotel(stop)
    stop.add_argument("state", choices=("stop", "resume"))
    stop.add_argument("--room-type-id", help="只调整指定房型")

    calendar = _command(
        subparsers, "calendar", "查询逐日容量、占用与价格", _calendar
    )
    _room_type(calendar)
    _period(calendar)


def _add_operations_commands(subparsers) -> None:
    rooms = _command(subparsers, "rooms", "查询酒店实际客房和房态", _rooms)
    _hotel(rooms)
    mark = _command(
        subparsers, "mark-room", "更新无人入住客房的房态", _mark_room
    )
    _hotel(mark)
    mark.add_argument("number", metavar="房号")
    mark.add_argument("status", choices=("ready", "dirty", "maintenance"))

    extend = _command(
        subparsers, "extend-arrival", "登记已确认的延迟到店安排", _extend
    )
    _order(extend)
    _request(extend)
    extend.add_argument(
        "--until",
        required=True,
        type=_instant,
        help="新的最晚到店时间（本地 ISO 时间）",
    )
    extend.add_argument("--contact", required=True, help="顾客联络记录")

    check_in = _command(
        subparsers, "check-in", "核验入住人并人工分房", _check_in
    )
    _order(check_in)
    _request(check_in)
    check_in.add_argument(
        "--room",
        dest="room_numbers",
        action="append",
        required=True,
        help="房号，每间分别填写",
    )
    check_in.add_argument(
        "--verified-guest",
        dest="verified_guests",
        action="append",
        required=True,
        help="人工核验证件后的入住人姓名，可重复填写",
    )

    preview = _command(
        subparsers, "checkout-preview", "试算当前退房结算", _checkout_preview
    )
    _order(preview)
    checkout = _command(subparsers, "checkout", "确认试算后办理退房", _checkout)
    _order(checkout)
    _request(checkout)
    checkout.add_argument(
        "--settlement-token", required=True, help="退房试算返回的结算令牌"
    )
    checkout.add_argument(
        "--confirm", action="store_true", help="确认已向顾客核对费用"
    )

    _command(
        subparsers, "expire", "执行待支付超时和未到店任务", _expire, public=True
    )
    refunds = _command(subparsers, "refunds", "查看订单的退款事项", _refunds)
    _order(refunds)
    retry = _command(subparsers, "retry-refund", "处理已有退款事项", _retry)
    retry.add_argument("refund_id", metavar="退款ID")
    retry.add_argument(
        "--simulate-failure",
        action="store_true",
        help="这次模拟渠道失败并保留退款事项",
    )

    audit = _command(subparsers, "audit", "按账号权限读取操作审计", _audit)
    audit.add_argument("--hotel-id", help="筛选指定酒店")
    audit.add_argument("--limit", type=_positive, default=30, help="最多记录数")
    summary = _command(subparsers, "summary", "查询区间内的经营汇总", _summary)
    _hotel(summary)
    _period(summary)


def _add_governance_commands(subparsers) -> None:
    freeze = _command(
        subparsers, "hotel-freeze", "登记酒店临时停业或恢复营业", _freeze_hotel
    )
    _hotel(freeze)
    freeze.add_argument("state", choices=("freeze", "resume"))
    freeze.add_argument("--reason", required=True, help="停业或恢复依据")

    cancel = _command(
        subparsers,
        "cancel-for-hotel",
        "因酒店无法履约取消并受理全额退款",
        _cancel_for_hotel,
    )
    _order(cancel)
    _request(cancel)
    cancel.add_argument("--reason", required=True, help="酒店原因")
    cancel.add_argument("--evidence", required=True, help="沟通或紧急处置依据")

    complaint = _command(
        subparsers, "complain", "提交与本人订单有关的投诉", _complain
    )
    _order(complaint)
    complaint.add_argument("--text", required=True, help="投诉描述")
    complaint.add_argument("--evidence", default="", help="证据摘要")

    append = _command(
        subparsers, "complaint-append", "补充投诉材料", _append_complaint
    )
    append.add_argument("complaint_id", metavar="投诉ID")
    append.add_argument("--text", required=True, help="补充内容")

    update = _command(
        subparsers,
        "complaint-update",
        "登记投诉进展或处理结果",
        _update_complaint,
    )
    update.add_argument("complaint_id", metavar="投诉ID")
    update.add_argument("status", choices=("processing", "closed"))
    update.add_argument("--conclusion", default="", help="处理结论")

    complaints = _command(
        subparsers, "complaints", "查看权限范围内的投诉", _complaints
    )
    complaints.add_argument("--hotel-id", help="筛选指定酒店")


def _parser(*, interactive: bool = False) -> _Parser:
    parser = _Parser(
        prog="boan",
        description="泊岸酒店预订系统",
        epilog="用 boan 命令名 --help 查看参数。金额以元输入，输出以分记录。",
        allow_abbrev=False,
    )
    if not interactive:
        default_path = os.environ.get("BOAN_DB", "boan.sqlite3")
        parser.add_argument(
            "--db",
            type=pathlib.Path,
            default=default_path,
            help="SQLite 文件，默认 boan.sqlite3",
        )
        parser.add_argument(
            "--token",
            default=os.environ.get("BOAN_TOKEN"),
            help="会话令牌，也可用 BOAN_TOKEN",
        )
    parser.add_argument("--compact", action="store_true", help="单行 JSON 输出")
    subparsers = parser.add_subparsers(
        dest="command", required=True, metavar="命令", title="可用命令"
    )
    _add_identity_commands(subparsers)
    _add_search_commands(subparsers)
    _add_booking_commands(subparsers)
    _add_catalog_commands(subparsers)
    _add_operations_commands(subparsers)
    _add_governance_commands(subparsers)
    if not interactive:
        subparsers.add_parser("shell", help="打开保留登录会话的交互终端")
    return parser


def _init(context: _Context, _args: argparse.Namespace) -> dict[str, bool]:
    context.store.initialize()
    return {"initialized": True}


def _seed(context: _Context, _args: argparse.Namespace) -> object:
    context.store.initialize()
    db.seed_demo(context.store)
    return {"seeded": True}


def _register(context: _Context, args: argparse.Namespace) -> dict[str, str]:
    return {"user_id": context.identity.register(args.phone, _password())}


def _login(context: _Context, args: argparse.Namespace) -> object:
    token = context.identity.login(args.phone, _password())
    context.session.token = token
    if args.token_only:
        return token
    if context.session.interactive:
        return {"logged_in": args.phone}
    return {"token": token}


def _logout(context: _Context, _args: argparse.Namespace) -> dict[str, bool]:
    context.identity.logout(context.token)
    context.session.token = None
    return {"logged_out": True}


def _verify(context: _Context, _args: argparse.Namespace) -> object:
    return context.identity.verify(context.token, _password())


def _whoami(context: _Context, _args: argparse.Namespace) -> object:
    return context.actor


def _search(context: _Context, args: argparse.Namespace) -> object:
    return catalog.Catalog(context.store).search(
        args.city,
        args.check_in,
        args.check_out,
        args.rooms,
        args.guests,
        hotel_id=args.hotel_id,
        room_type_id=args.room_type,
        bed_type=args.bed_type,
        min_total=args.min_total,
        max_total=args.max_total,
        stars=args.stars,
        facilities=args.facility,
        page=args.page,
        page_size=args.page_size,
        descending=args.descending,
    )


def _quote(context: _Context, args: argparse.Namespace) -> object:
    return booking.Booking(context.store).quote(
        args.room_type_id,
        args.check_in,
        args.check_out,
        args.rooms,
        args.guests,
    )


def _book(context: _Context, args: argparse.Namespace) -> object:
    return booking.Booking(context.store).create(
        context.actor,
        args.room_type_id,
        args.check_in,
        args.check_out,
        args.rooms,
        args.guests,
        args.quote_token,
        args.key,
        allow_repeat=args.allow_repeat,
    )


def _orders(context: _Context, _args: argparse.Namespace) -> object:
    return booking.Booking(context.store).list_orders(context.actor)


def _detail(context: _Context, args: argparse.Namespace) -> object:
    return booking.Booking(context.store).detail(context.actor, args.order_id)


def _pay(context: _Context, args: argparse.Namespace) -> object:
    return booking.Booking(context.store).pay(
        context.actor, args.order_id, args.version, args.key
    )


def _change_quote(context: _Context, args: argparse.Namespace) -> object:
    return booking.Booking(context.store).change_quote(
        context.actor,
        args.order_id,
        args.check_in,
        args.check_out,
        args.rooms,
        args.guests,
        room_type_id=args.room_type,
    )


def _change(context: _Context, args: argparse.Namespace) -> object:
    return booking.Booking(context.store).change(
        context.actor,
        args.order_id,
        args.version,
        args.check_in,
        args.check_out,
        args.rooms,
        args.guests,
        args.quote_token,
        args.key,
        room_type_id=args.room_type,
    )


def _correct(context: _Context, args: argparse.Namespace) -> object:
    return booking.Booking(context.store).correct_guests(
        context.actor, args.order_id, args.version, args.guests, args.key
    )


def _cancel(context: _Context, args: argparse.Namespace) -> object:
    return booking.Booking(context.store).cancel(
        context.actor, args.order_id, args.version, args.key
    )


def _save_hotel(context: _Context, args: argparse.Namespace) -> object:
    return catalog.Catalog(context.store).save_hotel(
        context.actor,
        args.hotel_id,
        name=args.name,
        city=args.city,
        address=args.address,
        stars=args.stars,
        facilities=args.facility,
        check_in_time=args.arrival_time,
        check_out_time=args.departure_time,
        latest_arrival_time=args.arrival_cutoff,
    )


def _submit_hotel(context: _Context, args: argparse.Namespace) -> object:
    return catalog.Catalog(context.store).submit_hotel(
        context.actor, args.hotel_id
    )


def _review_hotel(context: _Context, args: argparse.Namespace) -> object:
    return catalog.Catalog(context.store).review_hotel(
        context.actor, args.hotel_id, args.status, args.reason
    )


def _save_room_type(context: _Context, args: argparse.Namespace) -> object:
    return catalog.Catalog(context.store).save_room_type(
        context.actor,
        args.room_type_id,
        hotel_id=args.hotel_id,
        name=args.name,
        bed_type=args.bed_type,
        guest_capacity=args.guest_capacity,
        base_price=args.base_price,
    )


def _save_room(context: _Context, args: argparse.Namespace) -> object:
    return catalog.Catalog(context.store).save_room(
        context.actor, args.room_id, args.room_type_id, args.number
    )


def _set_day(context: _Context, args: argparse.Namespace) -> object:
    return catalog.Catalog(context.store).set_day(
        context.actor,
        args.room_type_id,
        args.day,
        capacity=args.capacity,
        price=args.price,
        stopped=args.stopped,
        use_base_price=args.use_base_price,
    )


def _set_stop(context: _Context, args: argparse.Namespace) -> object:
    return catalog.Catalog(context.store).set_stop(
        context.actor,
        args.hotel_id,
        args.state == "stop",
        room_type_id=args.room_type_id,
    )


def _calendar(context: _Context, args: argparse.Namespace) -> object:
    return catalog.Catalog(context.store).calendar(
        context.actor, args.room_type_id, args.start, args.end
    )


def _rooms(context: _Context, args: argparse.Namespace) -> object:
    return operations.Operations(context.store).list_rooms(
        context.actor, args.hotel_id
    )


def _mark_room(context: _Context, args: argparse.Namespace) -> object:
    return operations.Operations(context.store).mark_room(
        context.actor, args.hotel_id, args.number, args.status
    )


def _extend(context: _Context, args: argparse.Namespace) -> object:
    return operations.Operations(context.store).extend_arrival(
        context.actor,
        args.order_id,
        args.version,
        args.until,
        args.contact,
        key=args.key,
    )


def _check_in(context: _Context, args: argparse.Namespace) -> object:
    return operations.Operations(context.store).check_in(
        context.actor,
        args.order_id,
        args.version,
        args.room_numbers,
        args.verified_guests,
        key=args.key,
    )


def _checkout_preview(context: _Context, args: argparse.Namespace) -> object:
    return operations.Operations(context.store).checkout_preview(
        context.actor, args.order_id
    )


def _checkout(context: _Context, args: argparse.Namespace) -> object:
    return operations.Operations(context.store).checkout(
        context.actor,
        args.order_id,
        args.version,
        confirmed=args.confirm,
        key=args.key,
        settlement_token=args.settlement_token,
    )


def _expire(context: _Context, _args: argparse.Namespace) -> object:
    return operations.Operations(context.store).run_due()


def _refunds(context: _Context, args: argparse.Namespace) -> object:
    return operations.Operations(context.store).list_refunds(
        context.actor, args.order_id
    )


def _retry(context: _Context, args: argparse.Namespace) -> object:
    return operations.Operations(context.store).retry_refund(
        context.actor, args.refund_id, simulate_failure=args.simulate_failure
    )


def _audit(context: _Context, args: argparse.Namespace) -> object:
    return operations.Operations(context.store).audit_entries(
        context.actor, hotel_id=args.hotel_id, limit=args.limit
    )


def _summary(context: _Context, args: argparse.Namespace) -> object:
    return operations.Operations(context.store).summary(
        context.actor,
        args.hotel_id,
        datetime.date.fromisoformat(args.start),
        datetime.date.fromisoformat(args.end),
    )


def _freeze_hotel(context: _Context, args: argparse.Namespace) -> object:
    return operations.Operations(context.store).set_hotel_freeze(
        context.actor, args.hotel_id, args.state == "freeze", args.reason
    )


def _cancel_for_hotel(context: _Context, args: argparse.Namespace) -> object:
    return operations.Operations(context.store).cancel_for_hotel(
        context.actor,
        args.order_id,
        args.version,
        args.reason,
        args.evidence,
        key=args.key,
    )


def _complain(context: _Context, args: argparse.Namespace) -> object:
    return operations.Operations(context.store).create_complaint(
        context.actor, args.order_id, args.text, args.evidence
    )


def _append_complaint(context: _Context, args: argparse.Namespace) -> object:
    return operations.Operations(context.store).append_complaint(
        context.actor, args.complaint_id, args.text
    )


def _update_complaint(context: _Context, args: argparse.Namespace) -> object:
    return operations.Operations(context.store).update_complaint(
        context.actor, args.complaint_id, args.status, args.conclusion
    )


def _complaints(context: _Context, args: argparse.Namespace) -> object:
    return operations.Operations(context.store).list_complaints(
        context.actor, hotel_id=args.hotel_id
    )


def _encode(value: object) -> object:
    if isinstance(value, (datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, sqlite3.Row):
        return dict(value)
    if dataclasses.is_dataclass(value):
        return dataclasses.asdict(value)
    raise TypeError(f"无法序列化 {type(value).__name__}")


def _execute(session: _Session, args: argparse.Namespace) -> int:
    """Resolve authorization, dispatch the command, and render its result."""
    try:
        identity = db.Identity(session.store)
        actor = None
        if not args.public:
            if not session.token:
                raise db.DomainError("请先登录，或提供会话令牌")
            actor = identity.authenticate(session.token)
        result = args.handler(_Context(session, identity, actor), args)
        if args.command == "login" and args.token_only:
            print(result)
        elif result is not None:
            indent = None if args.compact else 2
            print(
                json.dumps(
                    result, ensure_ascii=False, indent=indent, default=_encode
                )
            )
    except db.DomainError as error:
        print(f"操作失败：{error}", file=sys.stderr)
        return 1
    except sqlite3.Error as error:
        print(f"数据库错误：{error}", file=sys.stderr)
        return 1
    except OSError as error:
        print(f"读写失败：{error}", file=sys.stderr)
        return 1
    except EOFError:
        print("输入已结束。", file=sys.stderr)
        return 1
    return 0


def _interactive(session: _Session) -> int:
    """Run the command parser repeatedly with one local login session."""
    parser = _parser(interactive=True)
    print("泊岸酒店预订。输入 help 查看命令，输入 exit 离开。")
    prompt = "泊岸> " if sys.stdin.isatty() else ""
    while True:
        try:
            words = shlex.split(input(prompt))
        except EOFError:
            return 0
        except KeyboardInterrupt:
            print()
            continue
        except ValueError as error:
            print(f"参数错误：{error}", file=sys.stderr)
            continue
        if not words:
            continue
        if words == ["exit"]:
            return 0
        if words == ["help"]:
            parser.print_help()
            continue
        try:
            args = parser.parse_args(words)
            _execute(session, args)
        except _ShellExit:
            continue
        except KeyboardInterrupt:
            print()


def main(argv: Sequence[str] | None = None) -> int:
    """Parse and execute commands, returning a process exit status."""
    try:
        args = _parser().parse_args(argv)
        session = _Session(
            db.Store(args.db), args.token, args.command == "shell"
        )
        if session.interactive:
            return _interactive(session)
        return _execute(session, args)
    except _ShellExit as error:
        return error.status
    except KeyboardInterrupt:
        print("\n操作已中止。", file=sys.stderr)
        return 130
    except OSError as error:
        print(f"数据库路径错误：{error}", file=sys.stderr)
        return 1
