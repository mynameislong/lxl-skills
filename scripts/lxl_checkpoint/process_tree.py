"""仅控制本次启动的服务进程组，父进程提前退出也必须完成收尾。"""
import os
import signal
import subprocess
import time


if os.name == "nt":
    import ctypes as ct
    from ctypes import wintypes as wt

    kernel = ct.WinDLL("kernel32", use_last_error=True)
    for name in ("CreateJobObjectW", "CreateToolhelp32Snapshot", "OpenThread"):
        getattr(kernel, name).restype = wt.HANDLE

    class ThreadEntry(ct.Structure):
        _fields_ = [(name, wt.DWORD) for name in ("size", "usage", "tid", "pid", "base", "delta", "flags")]

    class Accounting(ct.Structure):
        _fields_ = [("times", ct.c_longlong * 4), ("faults", wt.DWORD), ("total", wt.DWORD),
                    ("active", wt.DWORD), ("terminated", wt.DWORD)]

    def checked(ok):
        if not ok:
            raise ct.WinError(ct.get_last_error())

    def resume_main(pid):
        # Popen 不公开主线程句柄。服务仍挂起，只有主线程，加入 Job 后才能派生子进程。
        snapshot = wt.HANDLE(kernel.CreateToolhelp32Snapshot(4, 0))
        checked(snapshot.value != wt.HANDLE(-1).value)
        try:
            entry = ThreadEntry(size=ct.sizeof(ThreadEntry))
            found = kernel.Thread32First(snapshot, ct.byref(entry))
            while found:
                if entry.pid == pid:
                    thread = wt.HANDLE(kernel.OpenThread(2, False, entry.tid))
                    checked(thread.value)
                    try:
                        checked(kernel.ResumeThread(thread) == 1)
                        return
                    finally:
                        kernel.CloseHandle(thread)
                found = kernel.Thread32Next(snapshot, ct.byref(entry))
            raise OSError("未找到挂起的服务主线程")
        finally:
            kernel.CloseHandle(snapshot)


def start_service(cmd, **kwargs):
    if os.name != "nt":
        return subprocess.Popen(cmd, start_new_session=True, **kwargs)
    job = wt.HANDLE(kernel.CreateJobObjectW(None, None))
    checked(job.value)
    proc = None
    try:
        # JOBOBJECT_EXTENDED_LIMIT_INFORMATION 的 LimitFlags 在两个 LARGE_INTEGER 之后。
        # KILL_ON_JOB_CLOSE 保证执行器异常退出时不留后台服务。
        limits = ct.create_string_buffer(144 if ct.sizeof(ct.c_void_p) == 8 else 112)
        wt.DWORD.from_buffer(limits, 16).value = 0x2000
        checked(kernel.SetInformationJobObject(job, 9, limits, ct.sizeof(limits)))
        proc = subprocess.Popen(cmd, creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | 4, **kwargs)
        checked(kernel.AssignProcessToJobObject(job, wt.HANDLE(int(proc._handle))))
        proc.service_job = job
        resume_main(proc.pid)
        return proc
    except BaseException:
        kernel.CloseHandle(job)
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        raise


def stop_service(proc, stop_timeout):
    """先停止整个受管组，再核对活动进程数。严禁按端口反查并杀死未知进程。"""
    early = proc.poll() is not None
    deadline = time.monotonic() + stop_timeout
    if os.name == "nt":
        job = proc.service_job
        try:
            checked(kernel.TerminateJobObject(job, 1))
            info = Accounting()
            while True:
                checked(kernel.QueryInformationJobObject(job, 1, ct.byref(info), ct.sizeof(info), None))
                empty = info.active == 0
                if empty or time.monotonic() >= deadline:
                    break
                time.sleep(.02)
        finally:
            kernel.CloseHandle(job)
        # Job 活动数可能先于进程句柄变为零，等待句柄就绪后才能读取真实退出码。
        proc.wait(timeout=max(0.1, deadline - time.monotonic()))
        method = "windows_job"
    else:
        method = "killpg"
        empty = False
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(proc.pid, sig)
                while time.monotonic() < deadline:
                    proc.poll()
                    os.killpg(proc.pid, 0)
                    time.sleep(.03)
            except ProcessLookupError:
                empty = True
                break
            deadline = time.monotonic() + 5
    return dict(exited=empty and proc.poll() is not None, exit_code=proc.returncode,
                method="already_exited" if early else method)


def run_managed(args, *, timeout, input=None, **kwargs):
    """辅助命令及嵌套批测都归属独立进程组；子进程继承输出句柄也不能拖住超时收尾。"""
    proc = start_service(args, stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)
    try:
        stdout, stderr = proc.communicate(input, timeout=timeout)
    finally:
        info = stop_service(proc, 3)
        if not info["exited"]:
            raise RuntimeError("辅助进程树未确认退出")
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream and not stream.closed:
                stream.close()
    return subprocess.CompletedProcess(args, proc.returncode, stdout, stderr)
