#!/usr/bin/env python3
"""PhoneCam 安装程序（Windows）。

两种用法：
  1) 打包后双击 PhoneCamSetup.exe —— tkinter 安装向导（选目录、快捷方式、开机自启、装完即运行）；
  2) 静默模式（自动化/批量部署）：
       PhoneCamSetup.exe --silent [--dir D:\\Apps\\PhoneCam] [--desktop] [--autostart] [--no-launch]
       PhoneCamSetup.exe --uninstall [--silent]

安装内容：
  - 复制 PhoneCam.exe 到安装目录（默认 %LOCALAPPDATA%\\Programs\\PhoneCam）
  - 本安装程序自身复制为 uninstall.exe（供控制面板「应用和功能」卸载）
  - 开始菜单快捷方式 + 可选桌面快捷方式；可选开机后台启动
  - 注册 HKCU 卸载信息（无需管理员权限，不改系统目录）
"""
import argparse
import os
import shutil
import subprocess
import sys
import threading
import time
import winreg

APP_NAME = "PhoneCam"
APP_VERSION = "2.7.2"
EXE_NAME = "PhoneCam.exe"
UNINST_NAME = "uninstall.exe"
REG_UNINST = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\PhoneCam"
REG_RUN = r"Software\Microsoft\Windows\CurrentVersion\Run"
CREATE_NO_WINDOW = 0x08000000


# ---------------------------------------------------------------- 基础工具
def default_dir():
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "Programs", APP_NAME)


def self_exe():
    return os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__)


def payload_path():
    """安装包内嵌的 PhoneCam.exe 位置（PyInstaller 解包目录；开发态取 dist/PhoneCam.exe）。"""
    base = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
    for cand in (os.path.join(base, EXE_NAME), os.path.join(base, "dist", EXE_NAME),
                 os.path.join(os.path.dirname(base), "dist", EXE_NAME)):
        if os.path.isfile(cand):
            return cand
    return None


def start_menu_dir():
    return os.path.join(os.environ.get("APPDATA") or "", r"Microsoft\Windows\Start Menu\Programs", APP_NAME)


def desktop_lnk():
    return os.path.join(os.environ.get("USERPROFILE") or os.path.expanduser("~"), "Desktop", APP_NAME + ".lnk")


def _run_hidden(args):
    return subprocess.run(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                          creationflags=CREATE_NO_WINDOW)


def make_shortcut(lnk, target, args="", workdir="", desc="", icon=None):
    """用系统自带的 WScript.Shell 创建 .lnk（不依赖第三方库）。"""
    os.makedirs(os.path.dirname(lnk), exist_ok=True)
    icon = icon or (target + ",0")
    ps = (
        "$ws = New-Object -ComObject WScript.Shell\n"
        "$sc = $ws.CreateShortcut('%s')\n"
        "$sc.TargetPath = '%s'\n"
        "$sc.Arguments = '%s'\n"
        "$sc.WorkingDirectory = '%s'\n"
        "$sc.IconLocation = '%s'\n"
        "$sc.Description = '%s'\n"
        "$sc.Save()\n"
    ) % (lnk.replace("'", "''"), target.replace("'", "''"), args.replace("'", "''"),
         workdir.replace("'", "''"), icon.replace("'", "''"), desc.replace("'", "''"))
    tmp = os.path.join(os.environ.get("TEMP") or os.getcwd(), "phonecam_lnk_%d.ps1" % int(time.time() * 1000))
    try:
        with open(tmp, "w", encoding="utf-8-sig") as f:
            f.write(ps)
        r = _run_hidden(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", tmp])
        if r.returncode != 0:
            raise RuntimeError("创建快捷方式失败：%s" % lnk)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _reg_set(path, name, value, kind=winreg.REG_SZ):
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, path, 0, winreg.KEY_SET_VALUE) as k:
        winreg.SetValueEx(k, name, 0, kind, value)


def _reg_del(path, name):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path, 0, winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, name)
    except OSError:
        pass


def _reg_del_tree(path):
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, path)
    except OSError:
        pass


# ---------------------------------------------------------------- 安装 / 卸载
def install(install_dir, desktop=False, autostart=False, start_menu=True, log=None):
    log = log or (lambda s: None)
    src = payload_path()
    if not src:
        raise RuntimeError("安装包内未找到 %s（请用 tools/build_setup.py 重新构建）" % EXE_NAME)
    install_dir = os.path.abspath(install_dir)
    log("安装目录：%s" % install_dir)
    os.makedirs(install_dir, exist_ok=True)

    dst_exe = os.path.join(install_dir, EXE_NAME)
    if os.path.abspath(src) == os.path.abspath(dst_exe):
        raise RuntimeError("安装目录不能是安装包自身所在目录")
    try:
        shutil.copy2(src, dst_exe)
    except PermissionError:
        raise RuntimeError("%s 正在运行，请先退出 PhoneCam（含桌面窗口/托盘）后重试。" % dst_exe)
    log("已复制主程序：%s（%.1f MB）" % (dst_exe, os.path.getsize(dst_exe) / 1048576.0))

    dst_un = os.path.join(install_dir, UNINST_NAME)
    if os.path.abspath(self_exe()) != os.path.abspath(dst_un):
        # 覆盖旧版卸载程序时偶发被占用（杀软/旧进程短时锁定），重试几次再放弃
        for attempt in range(3):
            try:
                shutil.copy2(self_exe(), dst_un)
                break
            except PermissionError:
                if attempt == 2:
                    log("提示：卸载程序被占用，跳过覆盖 uninstall.exe（旧版卸载程序仍可用）")
                else:
                    time.sleep(0.6)
        log("已写入卸载程序：%s" % dst_un)

    # 开始菜单
    if start_menu:
        sm = start_menu_dir()
        make_shortcut(os.path.join(sm, APP_NAME + ".lnk"), dst_exe, workdir=install_dir,
                      desc="PhoneCam —— 把手机变成电脑摄像头")
        make_shortcut(os.path.join(sm, "卸载 %s.lnk" % APP_NAME), dst_un, args="--uninstall",
                      workdir=install_dir, desc="卸载 PhoneCam", icon=dst_exe)
        log("已创建开始菜单快捷方式")

    if desktop:
        make_shortcut(desktop_lnk(), dst_exe, workdir=install_dir,
                      desc="PhoneCam —— 把手机变成电脑摄像头")
        log("已创建桌面快捷方式")
    else:
        try:
            os.remove(desktop_lnk())
        except OSError:
            pass

    # 卸载信息（控制面板 / 设置→应用）
    _reg_set(REG_UNINST, "DisplayName", "%s %s" % (APP_NAME, APP_VERSION))
    _reg_set(REG_UNINST, "DisplayVersion", APP_VERSION)
    _reg_set(REG_UNINST, "Publisher", APP_NAME)
    _reg_set(REG_UNINST, "InstallLocation", install_dir)
    _reg_set(REG_UNINST, "DisplayIcon", dst_exe + ",0")
    _reg_set(REG_UNINST, "UninstallString", '"%s" --uninstall' % dst_un)
    _reg_set(REG_UNINST, "QuietUninstallString", '"%s" --uninstall --silent' % dst_un)
    _reg_set(REG_UNINST, "NoModify", 1, winreg.REG_DWORD)
    _reg_set(REG_UNINST, "NoRepair", 1, winreg.REG_DWORD)
    try:
        _reg_set(REG_UNINST, "EstimatedSize", int(os.path.getsize(dst_exe) // 1024), winreg.REG_DWORD)
    except OSError:
        pass

    # 开机后台启动（只跑服务，不弹界面）
    if autostart:
        _reg_set(REG_RUN, APP_NAME, '"%s" --no-browser' % dst_exe)
    else:
        _reg_del(REG_RUN, APP_NAME)
    log("已注册卸载信息%s" % ("，并设为开机后台启动" if autostart else ""))
    return dst_exe


def uninstall(install_dir, silent=False, log=None):
    log = log or (lambda s: None)
    install_dir = os.path.abspath(install_dir)
    log("卸载目录：%s" % install_dir)
    # 先结束占用文件的 PhoneCam 进程
    try:
        _run_hidden(["taskkill", "/IM", EXE_NAME, "/F"])
        time.sleep(1.0)
    except Exception:
        pass
    for p in (desktop_lnk(), os.path.join(start_menu_dir(), APP_NAME + ".lnk"),
              os.path.join(start_menu_dir(), "卸载 %s.lnk" % APP_NAME)):
        try:
            os.remove(p)
        except OSError:
            pass
    try:
        os.rmdir(start_menu_dir())
    except OSError:
        pass
    _reg_del_tree(REG_UNINST)
    _reg_del(REG_RUN, APP_NAME)
    log("已移除快捷方式与注册表项")

    # 自删除：延迟 2 秒后删除安装目录（uninstall.exe 自身正在运行，必须先退出）
    if os.path.isdir(install_dir):
        try:
            for name in os.listdir(install_dir):
                if name.lower() in (UNINST_NAME.lower(),):
                    continue
                p = os.path.join(install_dir, name)
                try:
                    if os.path.isdir(p):
                        shutil.rmtree(p)
                    else:
                        os.remove(p)
                except OSError:
                    pass
        except OSError:
            pass
        subprocess.Popen('cmd /c ping -n 3 127.0.0.1 >nul & rmdir /s /q "%s"' % install_dir,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=CREATE_NO_WINDOW)
    log("卸载完成")
    return True


def launch_app(exe_path):
    try:
        os.startfile(exe_path)  # noqa
        return True
    except Exception:
        try:
            subprocess.Popen([exe_path], cwd=os.path.dirname(exe_path),
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        except Exception:
            return False


# ---------------------------------------------------------------- 图形向导
def run_gui():
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    root = tk.Tk()
    root.title("%s 安装程序 %s" % (APP_NAME, APP_VERSION))
    root.geometry("600x430")
    root.resizable(False, False)
    try:
        root.iconify()
        root.deiconify()
    except Exception:
        pass

    frm = ttk.Frame(root, padding=22)
    frm.pack(fill="both", expand=True)

    ttk.Label(frm, text="PhoneCam  %s" % APP_VERSION, font=("Microsoft YaHei UI", 16, "bold")).pack(anchor="w")
    ttk.Label(frm, text="把手机变成电脑摄像头：手机浏览器扫码即用，电脑端为桌面应用窗口（无需网页）。",
              wraplength=540, foreground="#444").pack(anchor="w", pady=(4, 14))

    row = ttk.Frame(frm)
    row.pack(fill="x")
    ttk.Label(row, text="安装目录：").pack(side="left")
    dir_var = tk.StringVar(value=default_dir())
    ent = ttk.Entry(row, textvariable=dir_var, width=52)
    ent.pack(side="left", padx=(4, 6), fill="x", expand=True)

    def browse():
        d = filedialog.askdirectory(initialdir=dir_var.get() or default_dir(), title="选择安装目录")
        if d:
            dir_var.set(os.path.normpath(d))

    ttk.Button(row, text="浏览…", command=browse).pack(side="left")

    desktop_var = tk.BooleanVar(value=True)
    auto_var = tk.BooleanVar(value=False)
    run_var = tk.BooleanVar(value=True)
    opts = ttk.Frame(frm)
    opts.pack(fill="x", pady=(12, 4))
    ttk.Checkbutton(opts, text="创建桌面快捷方式", variable=desktop_var).pack(anchor="w")
    ttk.Checkbutton(opts, text="开机自动后台启动（只运行服务，不弹窗）", variable=auto_var).pack(anchor="w", pady=2)
    ttk.Checkbutton(opts, text="安装完成后立即运行 PhoneCam", variable=run_var).pack(anchor="w")

    ttk.Separator(frm).pack(fill="x", pady=12)
    status = ttk.Label(frm, text="点击「安装」开始。无需管理员权限，不会修改系统目录。", wraplength=540)
    status.pack(anchor="w")
    bar = ttk.Progressbar(frm, mode="indeterminate")
    bar.pack(fill="x", pady=(8, 12))

    btns = ttk.Frame(frm)
    btns.pack(fill="x")
    install_btn = ttk.Button(btns, text="安装")
    install_btn.pack(side="right")
    ttk.Button(btns, text="退出", command=root.destroy).pack(side="right", padx=(0, 8))

    def ui_log(msg):
        status.config(text=msg)
        root.update_idletasks()

    def do_install():
        d = dir_var.get().strip().strip('"')
        if not d:
            messagebox.showwarning(APP_NAME, "请选择安装目录")
            return
        install_btn.config(state="disabled")
        bar.start(12)

        def work():
            err = None
            exe = None
            try:
                exe = install(d, desktop=desktop_var.get(), autostart=auto_var.get(), log=ui_log)
            except Exception as e:
                err = e

            def done():
                bar.stop()
                if err is not None:
                    install_btn.config(state="normal")
                    ui_log("安装失败：%s" % err)
                    messagebox.showerror(APP_NAME, "安装失败：\n%s" % err)
                    return
                if run_var.get() and exe:
                    launch_app(exe)
                messagebox.showinfo(APP_NAME, "PhoneCam 安装完成。\n\n程序位置：%s\n双击桌面/开始菜单的 PhoneCam 即可启动。\n手机浏览器扫描控制台里的二维码即可接入。" % d)
                root.destroy()

            root.after(0, done)

        threading.Thread(target=work, daemon=True).start()

    install_btn.config(command=do_install)
    root.mainloop()


def run_uninstall_gui(install_dir):
    import tkinter as tk
    from tkinter import messagebox

    root = tk.Tk()
    root.withdraw()
    if not messagebox.askyesno(APP_NAME, "确定要卸载 PhoneCam 吗？\n\n将删除：%s\n（安装目录内的录制文件、快照与设置也会一并删除）" % install_dir):
        root.destroy()
        return
    try:
        uninstall(install_dir, silent=False)
    except Exception as e:
        messagebox.showerror(APP_NAME, "卸载失败：%s" % e)
        root.destroy()
        return
    messagebox.showinfo(APP_NAME, "PhoneCam 已卸载。")
    root.destroy()


# ---------------------------------------------------------------- 入口
def main(argv=None):
    ap = argparse.ArgumentParser(prog=APP_NAME + "Setup")
    ap.add_argument("--silent", action="store_true", help="无界面安装/卸载")
    ap.add_argument("--dir", default=None, help="安装目录（默认 %%LOCALAPPDATA%%\\Programs\\PhoneCam；卸载时默认=卸载程序所在目录）")
    ap.add_argument("--desktop", action="store_true", help="（静默模式）也创建桌面快捷方式")
    ap.add_argument("--autostart", action="store_true", help="（静默模式）开机后台启动")
    ap.add_argument("--no-launch", action="store_true", help="（静默模式）安装后不启动")
    ap.add_argument("--uninstall", action="store_true", help="卸载 PhoneCam")
    ap.add_argument("--version", action="version", version="%s Setup %s" % (APP_NAME, APP_VERSION))
    args = ap.parse_args(argv)

    if args.dir:
        install_dir = os.path.abspath(args.dir)
    elif args.uninstall and getattr(sys, "frozen", False):
        # 卸载时不带 --dir：卸载的就是 uninstall.exe 自己所在的安装目录（支持自定义安装路径）
        install_dir = os.path.dirname(self_exe())
    else:
        install_dir = os.path.abspath(default_dir())
    if args.uninstall:
        if args.silent:
            uninstall(install_dir, silent=True, log=lambda s: None)
            return 0
        run_uninstall_gui(install_dir)
        return 0

    if args.silent:
        try:
            exe = install(install_dir, desktop=args.desktop, autostart=args.autostart, log=lambda s: None)
        except Exception as e:
            try:
                sys.stderr.write("install failed: %s\n" % e)
            except Exception:
                pass
            return 1
        if not args.no_launch:
            launch_app(exe)
        return 0

    run_gui()
    return 0


if __name__ == "__main__":
    sys.exit(main())
