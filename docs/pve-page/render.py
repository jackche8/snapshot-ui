#!/usr/bin/env python3
"""重新生成本目录里保险库页面（web/pve/）的截图。

截图由 tests/test_pve_page.py、tests/test_pve_page_save.py 和 tests/test_pve_page_async.py 在无头 Chromium（Playwright）里拍下：页面是真实的 web/pve/，
契约里的接口用 tests/fixtures/pve_api/ 的样例数据回答；真密码登录和真实时间点、「添加电脑」两个测试
把声明过的接口转给真实的页面服务，实时浏览那条真实链路上的测试（tests/test_vault_live_host.py 的宿主机一侧）
把全部接口都转过去；转过去的请求和回答同样按契约检查。本脚本只是把测试跑一遍，再把截图拷到这里。

用法（在仓库根目录）：
    python3 docs/pve-page/render.py
需要 pytest、playwright 和测试用的 Chromium（怎么找浏览器见 tests/test_snapshot_ui_e2e.py 的 find_chrome）。
不启动任何图形会话：运行前去掉 DISPLAY、WAYLAND_DISPLAY 和 DBUS_SESSION_BUS_ADDRESS。
"""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent


def main() -> int:
    if len(sys.argv) != 1:
        print(__doc__)
        return 2
    env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS")}
    # 截图、pytest 的临时目录、浏览器的临时文件都放进同一个临时目录，跑完整个删掉。
    # 用系统临时目录而不是仓库里的 .pp/tmp/：Chromium 的套接字路径（$TMPDIR/org.chromium.Chromium.XXXXXX/SingletonSocket）不能超过 107 个字符
    with tempfile.TemporaryDirectory(prefix="pve-page-render.") as tmp:
        shots_dir = Path(tmp) / "shots"
        shots_dir.mkdir()
        env.update(PVE_PAGE_SHOTS=str(shots_dir), TMPDIR=tmp)
        run = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", f"--basetemp={tmp}/pytest",
                              "tests/test_pve_page.py", "tests/test_pve_page_save.py", "tests/test_pve_page_async.py"], cwd=ROOT, env=env)
        if run.returncode != 0:
            print("页面测试没有全部通过，截图没有更新", file=sys.stderr)
            return run.returncode
        shots = sorted(shots_dir.glob("*.png"))
        for shot in shots:
            shutil.copyfile(shot, HERE / shot.name)
            print(shot.name)
    return 0 if shots else 1


if __name__ == "__main__":
    raise SystemExit(main())
