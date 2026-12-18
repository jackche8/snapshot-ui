"""PVE 页面管理功能（ppwiki #43，样式稿 A：⋯ 菜单 + 齿轮 + 弹窗）。

改密码、修复命令（含主机指纹变了）、名字不一致、移除电脑（排队 → 完成 → 卸载命令）、状态行的连不上/拒绝连接提示、
超过一天没成功的提醒、同步容器停了的顶部横幅。全部走 FakeApi：真实 vault_web 静态文件 + 权威夹具双向契约校验。
截图输出到 .pp/gate/pve-page/（或 $PVE_PAGE_SHOTS），文件名以 v4- 开头。
"""

from __future__ import annotations

import copy
from typing import Any

from test_pve_page import PHONE, fixture, until
from test_pve_page import browser, chain, fake, ui  # noqa: F401  （pytest 夹具）

REJOIN = "J0inC0de-Example_desktop00"
MISMATCH = "J0inC0de-Example_mismatch0"
REMOVE_ID = "1765626300-abcdef0123456789"
NEW_FP = "SHA256:6m3xR5S0yW1pQ8kZ2nB7vC4dF9gH0jK1lM2nO3pQ4rS (ssh-ed25519)"
OLD_FP = "SHA256:1a2b3c4d5e6f7g8h9i0j1k2l3m4n5o6p7q8r9s0t1uV (ssh-ed25519)"


def _more(t: Any, item: str) -> None:
    t.pg.locator('[data-key="top:more"]').click()
    t.pg.locator(f'[data-key="menu:{item}"]').click()
    t.pg.wait_for_selector(".dlg")


# ---------------------------------------------------------------------------
# 1. 齿轮 → 修改登录密码：两次不一致在页面上拦下；403/422/429 显示在对应位置且不登出；成功后保持登录
# ---------------------------------------------------------------------------

def test_change_password(fake: Any, ui: Any) -> None:
    api = fake()
    t = ui(api.base)
    pg = t.pg
    t.browse_row("projects").wait_for()

    pg.locator('[data-key="top:settings"]').click()
    pg.wait_for_selector('.dlg[aria-label="设置 · 修改登录密码"]')
    assert pg.evaluate("document.activeElement.id") == "pw-cur"
    t.shot("v4-password-form")

    def submit(cur: str, new: str, again: str) -> None:
        pg.fill("#pw-cur", cur)
        pg.fill("#pw-new", new)
        pg.fill("#pw-again", again)
        pg.press("#pw-again", "Enter")

    submit("old-example-pass", "new-example-password", "new-example-passwor")
    pg.wait_for_selector("#pw-again-e >> text=两次输入的不一样")
    assert api.asked("POST", "/api/password") == [] and pg.evaluate("document.activeElement.id") == "pw-again"

    submit("wrong-current-pass", "new-example-password", "new-example-password")
    pg.wait_for_selector("#pw-cur-e >> text=现在的密码不对，再试一次")
    assert pg.evaluate("document.activeElement.id") == "pw-cur" and pg.locator(".login").count() == 0
    t.shot("v4-password-wrong")

    submit("old-example-pass", "short", "short")
    pg.wait_for_selector("#pw-new-e >> text=" + fixture("password__error_short")["response"]["body"]["error"]["message"])

    submit("locked-current-pass", "new-example-password", "new-example-password")
    pg.wait_for_selector(".pwf > .err >> text=" + fixture("password__error_locked")["response"]["body"]["error"]["message"])

    submit("old-example-pass", "new-example-password", "new-example-password")
    pg.wait_for_selector(".dlg .banner.ok")
    assert t.text(".dlg .banner.ok") == fixture("password__ok")["response"]["body"]["note"] + "。"
    t.shot("v4-password-done")
    assert t.focused()["key"] == "dlg:done"
    pg.keyboard.press("Enter")
    assert pg.locator(".dlg").count() == 0 and t.focused()["key"] == "top:settings" and pg.locator(".login").count() == 0
    assert len(api.asked("POST", "/api/password")) == 4


# ---------------------------------------------------------------------------
# 2. ⋯ → 移除：输对电脑名才能点；202 排队 → 轮询 → 完成后给卸载命令；拒绝时可重试；200 直接完成
# ---------------------------------------------------------------------------

def test_remove_computer(fake: Any, ui: Any) -> None:
    api = fake("remove_result__pending")
    t = ui(api.base)
    pg = t.pg
    t.browse_row("projects").wait_for()

    # ⋯ 菜单：键盘可用，Esc 关闭后焦点回到 ⋯
    pg.locator('[data-key="top:more"]').click()
    pg.wait_for_selector('.menu[aria-label="desktop 的更多操作"]')
    t.shot("v4-more-menu")
    pg.locator('[data-key="menu:fix"]').focus()
    pg.keyboard.press("ArrowDown")
    assert t.focused()["key"] == "menu:remove"
    pg.keyboard.press("Escape")
    assert pg.locator(".menu").count() == 0 and t.focused()["key"] == "top:more"

    t.select_pc("laptop")
    pg.wait_for_selector(".statusbar.off")
    _more(t, "remove")
    dlg = pg.locator('.dlg[aria-label="移除电脑 laptop"]')
    go = dlg.locator('[data-key="dlg:remove"]')
    assert go.is_disabled() and t.focused()["inDialog"]
    text = t.text(".dlg .what")
    assert "封存为只读" in text and "一个都不删" in text and "从头开始备份" in text and "卸载命令" in text
    pg.fill("#rm-name", "Laptop")
    assert go.is_disabled()
    pg.fill("#rm-name", "laptop")
    assert go.is_enabled()
    t.no_overflow("remove confirm")
    t.shot("v4-remove-confirm")

    pg.press("#rm-name", "Enter")
    pg.wait_for_selector(".dlg .prog li.now >> text=排队中，等 PVE 处理…")
    assert api.asked("POST", "/api/remove") == [{"source": "laptop", "confirm": "laptop"}]
    pg.clock.fast_forward(2500)
    until(lambda: {"id": REMOVE_ID} in api.answered("GET", "/api/remove/result"), "polled the queued removal")
    t.shot("v4-remove-queued")

    api.use("remove_result__refused")
    pg.clock.fast_forward(2500)
    pg.wait_for_selector(".dlg .banner.bad >> text=" + fixture("remove_result__refused")["response"]["body"]["refused"]["message"])
    assert "历史一个时间点都没动" in t.text(".dlg .banner.bad")
    t.shot("v4-remove-refused")

    api.use("remove_result__done")
    pg.locator('[data-key="dlg:retry"]').click()
    pg.clock.fast_forward(2500)
    pg.wait_for_selector(".dlg .banner.ok >> text=laptop 已移除。")
    done = fixture("remove_result__done")["response"]["body"]["result"]
    assert t.text(".dlg .rs-sec .cmd code") == done["uninstall"] and done["archived_dataset"] in t.text(".dlg .banner.ok")
    t.shot("v4-remove-done")
    pg.locator('.dlg [data-key="dlg:done"]').click()
    assert pg.locator(".dlg").count() == 0 and t.focused()["key"] == "top:more"
    assert len(api.asked("POST", "/api/remove")) == 2

    # 200 直接完成（studio）；手机布局
    p = ui(api.base, PHONE)
    p.pg.wait_for_selector(".statusbar")
    p.select_pc("studio")
    p.pg.wait_for_selector(".statusbar.bad")
    p.pg.locator('[data-key="top:more"]').click()
    p.no_overflow("phone more menu")
    p.shot("v4-m-more-menu")
    p.pg.locator('[data-key="menu:remove"]').click()
    p.pg.fill("#rm-name", "studio")
    p.no_overflow("phone remove confirm")
    p.shot("v4-m-remove-confirm")
    p.pg.locator('[data-key="dlg:remove"]').click()
    p.pg.wait_for_selector(".dlg .banner.ok >> text=studio 已移除。")
    p.no_overflow("phone remove done")
    p.shot("v4-m-remove-done")
    assert api.asked("POST", "/api/remove")[-1] == {"source": "studio", "confirm": "studio"}


# ---------------------------------------------------------------------------
# 3. 拒绝连接 → 状态行「生成修复命令」→ 修复向导：主机指纹变了要明确「替换并继续」才带 replace_host_key
# ---------------------------------------------------------------------------

def test_fix_command_with_host_key_change(fake: Any, ui: Any) -> None:
    api = fake("overview__auth_failed", "join_start__rejoin", "join_status__rejoin_new")
    api.inject("POST", "/api/join/cancel", {"code": REJOIN}, 200, {"ok": True})
    t = ui(api.base)
    pg = t.pg
    pg.wait_for_selector(".statusbar .why-bad >> text=desktop 拒绝了 PVE 的连接。")
    t.shot("v4-status-refused")

    pg.locator('[data-key="status:fix"]').click()
    pg.wait_for_selector('.dlg[aria-label="修复 desktop"] .cmd >> text=sudo python3 /tmp/vault-join.py')
    assert api.asked("POST", "/api/join") == [{"name": "desktop", "root": "/data", "host": None, "port": 22}]
    assert "已有的历史不受影响" in t.text(".dlg .steps")
    t.shot("v4-fix-command")

    api.use("overview__auth_failed", "join_status__host_key_changed")
    pg.clock.fast_forward(2500)
    pg.wait_for_selector(".dlg .mismatch >> text=desktop 的主机指纹和原来登记的不一样")
    keys = t.text(".dlg .cmp.keys")
    assert OLD_FP in keys and NEW_FP in keys and "电脑重装过系统才会这样" in t.text(".dlg .mismatch")
    assert t.focused()["text"] == "不替换，取消", "the safe choice has the focus"
    t.no_overflow("host key changed")
    t.shot("v4-fix-host-key")

    api.use("overview__auth_failed", "join_status__rejoin_queued")
    pg.locator('.dlg [data-key="dlg:replace-key"]').click()
    pg.wait_for_selector(".dlg >> text=PVE 正在登记这台电脑…")
    assert api.asked("POST", "/api/join/confirm") == [{"code": REJOIN, "replace_host_key": True}]

    api.use("overview__auth_failed", "join_status__rejoin_done")
    pg.clock.fast_forward(2500)
    pg.wait_for_selector(".dlg .banner.ok >> text=已修复。")
    assert pg.locator(".dlg .cmd >> text=vault-uninstall.py").count() == 0
    t.shot("v4-fix-done")
    pg.locator(".dlg .btn", has_text="完成").click()
    assert pg.locator(".dlg").count() == 0 and t.focused()["key"] == "status:fix"

    # 指纹变了但不替换：取消，不带 replace_host_key
    api.use("overview__auth_failed", "join_start__rejoin", "join_status__host_key_changed")
    _more(t, "fix")
    pg.clock.fast_forward(2500)
    pg.wait_for_selector(".dlg .cmp.keys")
    pg.keyboard.press("Enter")
    pg.wait_for_selector(".dlg >> text=没有替换主机指纹，已取消。")
    assert api.asked("POST", "/api/join/cancel") == [{"code": REJOIN}]
    assert api.asked("POST", "/api/join/confirm") == [{"code": REJOIN, "replace_host_key": True}]


def test_fix_reopened_then_cancelled_regenerates_a_full_request(fake: Any, ui: Any) -> None:
    """回归（终审阻断）：修复弹窗关掉重开后取消，再「重新生成命令」和「重试」，请求体仍按契约给全 host/port。"""
    full = {"name": "desktop", "root": "/data", "host": None, "port": 22}
    api = fake("overview__auth_failed", "join_start__rejoin", "join_status__rejoin_new")
    api.inject("POST", "/api/join/cancel", {"code": REJOIN}, 200, {"ok": True})
    t = ui(api.base)
    pg = t.pg
    pg.locator('[data-key="status:fix"]').click()
    pg.wait_for_selector('.dlg[aria-label="修复 desktop"] .cmd')
    pg.keyboard.press("Escape")
    assert pg.locator(".dlg").count() == 0
    pg.locator('[data-key="status:fix"]').click()
    pg.wait_for_selector('.dlg[aria-label="修复 desktop"] .cmd')
    assert api.asked("POST", "/api/join") == [full], "reopening continues the join in progress"

    # 指纹变了、PVE 上没有原来的记录：「原来登记的」写「没有记录」；不替换 → 已取消
    changed = copy.deepcopy(fixture("join_status__host_key_changed")["response"]["body"])
    changed["old_fingerprints"] = []
    api.inject("GET", "/api/join", {"code": REJOIN}, 200, changed)
    pg.clock.fast_forward(2500)
    pg.wait_for_selector(".dlg .cmp.keys .old >> text=没有记录")
    pg.locator(".dlg .btn", has_text="不替换，取消").click()
    pg.wait_for_selector(".dlg >> text=没有替换主机指纹，已取消。")
    assert api.asked("POST", "/api/join/cancel") == [{"code": REJOIN}]

    # 重新生成命令（这次被限流）→ 重试：每次都是完整的请求体
    api.inject("POST", "/api/join", full, 429, fixture("join_start__error_too_many")["response"]["body"])
    pg.locator(".dlg .btn", has_text="重新生成命令").click()
    pg.wait_for_selector(".dlg .err >> text=" + fixture("join_start__error_too_many")["response"]["body"]["error"]["message"])
    api.uninject("POST", "/api/join", full)
    api.uninject("GET", "/api/join", {"code": REJOIN})
    pg.locator(".dlg .btn", has_text="重试").click()
    pg.wait_for_selector(".dlg .cmd >> text=sudo python3 /tmp/vault-join.py")
    assert api.asked("POST", "/api/join") == [full, full, full]
    assert api.bad == []


# ---------------------------------------------------------------------------
# 4. 添加电脑：电脑上登记的名字不一样 → 「改用 desktop」生成新命令，要在电脑上再运行一次
# ---------------------------------------------------------------------------

def test_add_computer_name_mismatch(fake: Any, ui: Any) -> None:
    api = fake("join_start__rejoin", "join_status__name_mismatch")
    started = copy.deepcopy(fixture("join_start__ok")["response"]["body"])
    started.update(code=MISMATCH, name="ubrutn", command=started["command"].replace(started["code"], MISMATCH))
    api.inject("POST", "/api/join", {"name": "ubrutn", "root": "/data", "host": None, "port": 22}, 200, started)
    t = ui(api.base)
    pg = t.pg
    t.browse_row("projects").wait_for()
    pg.locator('[data-key="top:pc"]').click()
    pg.locator('[data-key="menu:addpc"]').click()
    pg.fill("#j-name", "ubrutn")
    pg.fill("#j-root", "/data")
    pg.press("#j-root", "Enter")
    pg.wait_for_selector(".dlg .cmd")
    pg.clock.fast_forward(2500)
    pg.wait_for_selector(".dlg .mismatch >> text=这台电脑已经登记为 desktop，不能再用 ubrutn 加入")
    assert t.text(".dlg .cmp tr.diff") == "电脑名 desktop ubrutn"
    assert "名字对上以后才到这一步" in t.text(".dlg .steps > li:nth-child(3)")
    assert t.focused()["text"] == "改用 desktop"
    t.no_overflow("name mismatch")
    t.shot("v4-join-mismatch")

    # 改用电脑上的名字：地址和端口沿用这次加入的（PVE 给的 host：没填地址时是电脑报到的地址）
    seen = fixture("join_status__name_mismatch")["response"]["body"]["host"]
    corrected = {"name": "desktop", "root": "/data", "host": seen, "port": 22}
    api.inject("POST", "/api/join", corrected, 200, {**fixture("join_start__rejoin")["response"]["body"], "host": seen})
    api.use("join_start__rejoin", "join_status__rejoin_new")
    pg.keyboard.press("Enter")
    pg.wait_for_selector(".dlg >> text=已改用 desktop。这是新的命令，请在这台电脑上再运行一次。")
    assert api.asked("POST", "/api/join")[-1] == corrected
    assert "（已按这台电脑上登记的改正）" in t.text(".dlg .steps > li:first-child")
    assert REJOIN in t.text(".dlg .cmd code")
    t.shot("v4-join-mismatch-fixed")

    p = ui(api.base, PHONE)
    p.pg.wait_for_selector(".statusbar")
    api.use("join_start__rejoin", "join_status__name_mismatch")
    p.pg.locator('[data-key="top:pc"]').click()
    p.pg.locator('[data-key="menu:addpc"]').click()
    p.pg.fill("#j-name", "ubrutn")
    p.pg.fill("#j-root", "/data")
    p.pg.press("#j-root", "Enter")
    p.pg.wait_for_selector(".dlg .cmd")
    p.pg.clock.fast_forward(2500)
    p.pg.wait_for_selector(".dlg .mismatch")
    p.no_overflow("phone name mismatch")
    p.shot("v4-m-join-mismatch")


# ---------------------------------------------------------------------------
# 5. 状态行：离线给 restart ssh；超过一天没成功写明多久、上次成功和原因（没有「知道了」）；同步容器停了在顶部横幅
# ---------------------------------------------------------------------------

def test_status_notes_stale_alert_and_container_banner(fake: Any, ui: Any) -> None:
    api = fake("overview__auth_failed")
    t = ui(api.base)
    pg = t.pg
    pg.wait_for_selector('.statusbar [data-key="status:fix"]')
    assert pg.locator(".alertbar").count() == 0
    t.select_pc("laptop")
    pg.wait_for_selector(".statusbar .why-off >> text=laptop 离线。")
    bar = t.text(".statusbar .why")
    assert "开机、联网" in bar and t.text(".statusbar .why .cmd code") == "sudo systemctl restart ssh"
    t.no_overflow("offline note")
    t.shot("v4-status-offline")

    api.use("overview__stale_alert")
    pg.reload()
    pg.wait_for_selector(".alertbar .ab.bad")
    banner = t.text(".alertbar")
    assert "同步容器停了，所有电脑都暂停备份。" in banner and t.text(".alertbar .cmd code") == "pct start 120"
    t.select_pc("laptop")
    pg.wait_for_selector(".statusbar .why >> text=已经 36 小时没有备份成功。")
    assert "上次成功 12月11日 23:00。最近一次原因：电脑现在连不上" in t.text(".statusbar .why")
    assert t.text(".statusbar .why .cmd code") == "sudo systemctl restart ssh"
    assert pg.locator(".statusbar .btn, .alertbar .btn", has_text="知道了").count() == 0
    t.no_overflow("stale alert")
    t.shot("v4-status-stale")
    assert t.unnamed_buttons() == [] and t.duplicate_keys() == []

    p = ui(api.base, PHONE)
    p.pg.wait_for_selector(".alertbar .ab.bad")
    p.select_pc("laptop")
    p.pg.wait_for_selector(".statusbar .why >> text=已经 36 小时没有备份成功。")
    p.no_overflow("phone stale alert")
    p.shot("v4-m-status-stale")

    api.use("overview__auth_failed")
    p.pg.reload()
    p.pg.wait_for_selector('.statusbar [data-key="status:fix"]')
    p.no_overflow("phone refused")
    p.shot("v4-m-status-refused")
