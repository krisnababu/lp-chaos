from pathlib import Path, PureWindowsPath
from typing import NamedTuple
from unittest import mock

import pytest

import libs.Utils.DiskSpdWorkload as MUT
from libs.CustomTypes import NamedDict
from libs.Utils.CmdExec import CmdRes


class WorkloadContext(NamedTuple):
    workload: MUT.DiskSpdWorkload
    vm: mock.Mock
    winVM: mock.Mock
    cfg: NamedDict


def NewFxtCfg(**winStressOverrides: object) -> NamedDict:
    return NamedDict(
        fxtInf=NamedDict(gstCfg=NamedDict(usrCrd=NamedDict(
            sshUsr='qa-usr',
            sshKey=NamedDict(prv='/fake/id_ed25519', pub='/fake/id_ed25519.pub'),
        ))),
        testPars=NamedDict(WinStress=NamedDict(**{
            'diskspdDir': '$env:HOMEDRIVE\\DiskSpd',
            'diskspdExe': 'diskspd.exe',
            'diskspdArchive': 'DiskSpd.zip',
            'diskspdUrl': 'https://example.com/diskspd.zip',
            'diskspdArchiveSHA256': 'deadbeef',
            'diskspdScript': 'diskspd--stress.ps1',
            'taskName': 'DiskSpd',
            'taskArgs': '-Threads 8',
            **winStressOverrides,
        })),
    )


def NewRunContext(**overrides: object) -> MUT._RunContext:
    return MUT._RunContext(**{
        'runId': 'aabbccdd',
        'taskName': 'DiskSpd-aabbccdd',
        'diskspdScript': 'diskspd--stress-aabbccdd.ps1',
        'diskspdDir': '$env:HOMEDRIVE\\DiskSpd-aabbccdd',
        **overrides,
    })


def NewWorkload(
    monkeypatch: pytest.MonkeyPatch,
    fxtCfg: NamedDict | None = None,
    vm: mock.Mock | None = None,
) -> WorkloadContext:
    vm = vm if (vm is not None) else mock.Mock(name='vm')
    vm.ssh = mock.Mock(name='ssh')
    winVM = mock.Mock(name='winVM')
    winVMClass = mock.Mock(return_value=winVM)
    monkeypatch.setattr(MUT, 'WindowsGuestOps', winVMClass)
    fxtCfg = fxtCfg if (fxtCfg is not None) else NewFxtCfg()

    workload = MUT.DiskSpdWorkload(vm=vm, fxtCfg=fxtCfg)
    return WorkloadContext(workload, vm, winVM, workload.cfg)


@pytest.fixture(name='workload')
def Workload(monkeypatch: pytest.MonkeyPatch) -> WorkloadContext:
    return NewWorkload(monkeypatch)


def test_Init_ReusesSuppliedVMInstanceWithoutRebuildingIt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vm = mock.Mock(name='vm')

    ctx = NewWorkload(monkeypatch, vm=vm)

    assert (ctx.workload.vm is vm)


def test_Init_BuildsWindowsGuestOpsWithSuppliedVMAndMergesTestPars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fxtCfg = NewFxtCfg(taskName='CustomTask')

    ctx = NewWorkload(monkeypatch, fxtCfg=fxtCfg)

    MUT.WindowsGuestOps.assert_called_once_with(ctx.vm)
    assert (ctx.workload.winVM is MUT.WindowsGuestOps.return_value)
    assert (ctx.workload.cfg == fxtCfg.testPars.WinStress)
    assert (ctx.workload.cfg.taskName == 'CustomTask')


def test_RebootAndVerify_ReturnsTrueWhenBootTimeChanges(
    workload: WorkloadContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waitUntilRebooted = mock.Mock(return_value=True)
    monkeypatch.setattr(MUT.VirtualMachine, 'waitUntilRebooted', waitUntilRebooted)
    workload.winVM.GetBootTime.side_effect = ['2026-01-01T00:00:00', '2026-01-01T01:00:00']
    workload.winVM.Reboot.return_value = True

    assert (workload.workload.RebootAndVerify() is True)
    workload.winVM.Reboot.assert_called_once()
    waitUntilRebooted.assert_called_once_with(
        oc=workload.vm.cli.oc,
        vmName=workload.vm.name,
        ns=workload.vm.namespace,
        attempts=20,
        pollIntervalSec=20,
    )


def test_RebootAndVerify_ReturnsFalseWhenInitialBootTimeUnavailable(
    workload: WorkloadContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waitUntilRebooted = mock.Mock()
    monkeypatch.setattr(MUT.VirtualMachine, 'waitUntilRebooted', waitUntilRebooted)
    workload.winVM.GetBootTime.return_value = None

    assert (workload.workload.RebootAndVerify() is False)
    workload.winVM.Reboot.assert_not_called()
    waitUntilRebooted.assert_not_called()


def test_RebootAndVerify_ReturnsFalseWhenRebootCommandFails(
    workload: WorkloadContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waitUntilRebooted = mock.Mock()
    monkeypatch.setattr(MUT.VirtualMachine, 'waitUntilRebooted', waitUntilRebooted)
    workload.winVM.GetBootTime.return_value = '2026-01-01T00:00:00'
    workload.winVM.Reboot.return_value = False

    assert (workload.workload.RebootAndVerify() is False)
    waitUntilRebooted.assert_not_called()


def test_RebootAndVerify_ReturnsFalseWhenGuestNeverBecomesReadyAgain(
    workload: WorkloadContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waitUntilRebooted = mock.Mock(return_value=False)
    monkeypatch.setattr(MUT.VirtualMachine, 'waitUntilRebooted', waitUntilRebooted)
    workload.winVM.GetBootTime.return_value = '2026-01-01T00:00:00'
    workload.winVM.Reboot.return_value = True

    assert (workload.workload.RebootAndVerify() is False)
    assert (workload.winVM.GetBootTime.call_count == 1)


def test_RebootAndVerify_ReturnsFalseWhenFinalBootTimeUnavailable(
    workload: WorkloadContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waitUntilRebooted = mock.Mock(return_value=True)
    monkeypatch.setattr(MUT.VirtualMachine, 'waitUntilRebooted', waitUntilRebooted)
    workload.winVM.GetBootTime.side_effect = ['2026-01-01T00:00:00', None]
    workload.winVM.Reboot.return_value = True

    assert (workload.workload.RebootAndVerify() is False)


def test_RebootAndVerify_ReturnsFalseWhenBootTimeUnchanged(
    workload: WorkloadContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waitUntilRebooted = mock.Mock(return_value=True)
    monkeypatch.setattr(MUT.VirtualMachine, 'waitUntilRebooted', waitUntilRebooted)
    workload.winVM.GetBootTime.side_effect = ['2026-01-01T00:00:00', '2026-01-01T00:00:00']
    workload.winVM.Reboot.return_value = True

    assert (workload.workload.RebootAndVerify() is False)


def test__EnsureDiskSpdInstalled_ReturnsExistingExePathWithoutDownloading(
    workload: WorkloadContext,
) -> None:
    workload.winVM.EnsurePath.return_value = 'C:\\DiskSpd'
    workload.vm.ssh.RunPowerShell.return_value = CmdRes(
        'C:\\Tools\\stress-tool.exe\n', '', 0, True,
    )

    result = workload.workload._EnsureDiskSpdInstalled(NewRunContext())

    assert (result == 'C:\\Tools\\stress-tool.exe')
    workload.vm.ssh.RunPowerShell.assert_called_once()
    workload.winVM.DownloadUtility.assert_not_called()
    workload.winVM.ExtractArchive.assert_not_called()


def test__EnsureDiskSpdInstalled_ReturnsNoneWhenArchiveSHA256NotConfigured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = NewWorkload(monkeypatch, fxtCfg=NewFxtCfg(diskspdArchiveSHA256=None))

    assert (ctx.workload._EnsureDiskSpdInstalled(NewRunContext()) is None)
    ctx.winVM.EnsurePath.assert_not_called()


def test__EnsureDiskSpdInstalled_ReturnsNoneWhenArchiveHashVerificationFails(
    workload: WorkloadContext,
) -> None:
    workload.winVM.EnsurePath.return_value = 'C:\\DiskSpd'
    notFound = CmdRes('', '', 0, True)
    workload.vm.ssh.RunPowerShell.return_value = notFound
    workload.winVM.DownloadUtility.return_value = True
    workload.winVM.VerifyFileHash.return_value = False

    result = workload.workload._EnsureDiskSpdInstalled(NewRunContext())

    assert (result is None)
    workload.winVM.VerifyFileHash.assert_called_once_with(
        str(PureWindowsPath('C:\\DiskSpd') / workload.cfg.diskspdArchive),
        workload.cfg.diskspdArchiveSHA256,
    )
    workload.winVM.ExtractArchive.assert_not_called()


def test__EnsureDiskSpdInstalled_DownloadsExtractsAndVerifiesWhenMissing(
    workload: WorkloadContext,
) -> None:
    workload.winVM.EnsurePath.return_value = 'C:\\DiskSpd'
    notFound = CmdRes('', '', 0, True)
    verifyFound = CmdRes('C:\\Tools\\stress-tool.exe\n', '', 0, True)
    testPathTrue = CmdRes('True\n', '', 0, True)
    workload.vm.ssh.RunPowerShell.side_effect = [notFound, verifyFound, testPathTrue]
    workload.winVM.DownloadUtility.return_value = True
    workload.winVM.ExtractArchive.return_value = True

    result = workload.workload._EnsureDiskSpdInstalled(NewRunContext())

    assert (result == 'C:\\Tools\\stress-tool.exe')
    workload.winVM.DownloadUtility.assert_called_once_with(
        workload.cfg.diskspdUrl, 'C:\\DiskSpd',
    )
    workload.winVM.ExtractArchive.assert_called_once_with(
        PureWindowsPath('C:\\DiskSpd') / workload.cfg.diskspdArchive,
    )
    assert (workload.vm.ssh.RunPowerShell.call_count == 3)


def test__EnsureDiskSpdInstalled_ReturnsNoneWhenDownloadFails(
    workload: WorkloadContext,
) -> None:
    workload.winVM.EnsurePath.return_value = 'C:\\DiskSpd'
    workload.vm.ssh.RunPowerShell.return_value = CmdRes('', '', 0, True)
    workload.winVM.DownloadUtility.return_value = False

    assert (workload.workload._EnsureDiskSpdInstalled(NewRunContext()) is None)
    workload.winVM.ExtractArchive.assert_not_called()


def test__EnsureDiskSpdInstalled_ReturnsNoneWhenExtractFails(
    workload: WorkloadContext,
) -> None:
    workload.winVM.EnsurePath.return_value = 'C:\\DiskSpd'
    workload.vm.ssh.RunPowerShell.return_value = CmdRes('', '', 0, True)
    workload.winVM.DownloadUtility.return_value = True
    workload.winVM.ExtractArchive.return_value = False

    assert (workload.workload._EnsureDiskSpdInstalled(NewRunContext()) is None)


def test__EnsureDiskSpdInstalled_ReturnsNoneWhenVerificationListingFails(
    workload: WorkloadContext,
) -> None:
    workload.winVM.EnsurePath.return_value = 'C:\\DiskSpd'
    notFound = CmdRes('', '', 0, True)
    verifyFailed = CmdRes('', 'boom', 1, False)
    workload.vm.ssh.RunPowerShell.side_effect = [notFound, verifyFailed]
    workload.winVM.DownloadUtility.return_value = True
    workload.winVM.ExtractArchive.return_value = True

    assert (workload.workload._EnsureDiskSpdInstalled(NewRunContext()) is None)


def test__EnsureDiskSpdInstalled_ReturnsNoneWhenFinalTestPathFalse(
    workload: WorkloadContext,
) -> None:
    workload.winVM.EnsurePath.return_value = 'C:\\DiskSpd'
    notFound = CmdRes('', '', 0, True)
    verifyFound = CmdRes('C:\\Tools\\stress-tool.exe\n', '', 0, True)
    testPathFalse = CmdRes('False\n', '', 0, True)
    workload.vm.ssh.RunPowerShell.side_effect = [notFound, verifyFound, testPathFalse]
    workload.winVM.DownloadUtility.return_value = True
    workload.winVM.ExtractArchive.return_value = True

    assert (workload.workload._EnsureDiskSpdInstalled(NewRunContext()) is None)


def test__EnsureDiskSpdInstalled_ReturnsNoneWhenEnsurePathFails(
    workload: WorkloadContext,
) -> None:
    workload.winVM.EnsurePath.return_value = None

    assert (workload.workload._EnsureDiskSpdInstalled(NewRunContext()) is None)
    workload.vm.ssh.RunPowerShell.assert_not_called()


def test__EnsureDiskSpdInstalled_ReturnsNoneOnUnexpectedException(
    workload: WorkloadContext,
) -> None:
    workload.winVM.EnsurePath.side_effect = RuntimeError('boom')

    assert (workload.workload._EnsureDiskSpdInstalled(NewRunContext()) is None)


def test__StartDiskSpd_ReturnsFalseWhenInstallFails(
    workload: WorkloadContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        workload.workload, '_EnsureDiskSpdInstalled', mock.Mock(return_value=None),
    )

    result = workload.workload._StartDiskSpd(
        NewRunContext(), Path('/local/diskspd--stress.ps1'),
    )

    assert (result == (False, 'Download Failed'))
    workload.winVM.EnsurePath.assert_not_called()


def test__StartDiskSpd_ReturnsFalseWhenEnsurePathFails(
    workload: WorkloadContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        workload.workload, '_EnsureDiskSpdInstalled',
        mock.Mock(return_value='C:\\Tools\\stress-tool.exe'),
    )
    workload.winVM.EnsurePath.return_value = None

    result = workload.workload._StartDiskSpd(
        NewRunContext(), Path('/local/diskspd--stress.ps1'),
    )

    assert (result == (False, 'Not able to ensure diskspd script path'))
    workload.winVM.SendFile.assert_not_called()


def test__StartDiskSpd_ReturnsFalseWhenSendFileFails(
    workload: WorkloadContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        workload.workload, '_EnsureDiskSpdInstalled',
        mock.Mock(return_value='C:\\Tools\\stress-tool.exe'),
    )
    workload.winVM.EnsurePath.return_value = 'C:\\DiskSpd\\diskspd--stress.ps1'
    workload.winVM.SendFile.return_value = False

    result = workload.workload._StartDiskSpd(
        NewRunContext(), Path('/local/diskspd--stress.ps1'),
    )

    assert (result == (False, 'Trigger script upload failed'))
    workload.winVM.RegisterAndStartTask.assert_not_called()


@pytest.mark.parametrize('success,stderr', [(True, ''), (False, 'boom')])
def test__StartDiskSpd_ReturnsResultFromRegisterAndStartTask(
    workload: WorkloadContext,
    monkeypatch: pytest.MonkeyPatch,
    success: bool,
    stderr: str,
) -> None:
    localScript = Path('/local/diskspd--stress.ps1')
    exePath = 'C:\\Tools\\stress-tool.exe'
    diskspdLogs = 'C:\\DiskSpd\\Logs'
    run = NewRunContext()
    monkeypatch.setattr(
        workload.workload, '_EnsureDiskSpdInstalled',
        mock.Mock(return_value=exePath),
    )
    workload.winVM.EnsurePath.return_value = diskspdLogs
    workload.winVM.SendFile.return_value = True
    stdout = 'task-start-accepted\n' if success else ''
    workload.winVM.RegisterAndStartTask.return_value = CmdRes(
        stdout, stderr, (0 if success else 1), success,
    )
    workload.winVM.FindProcessIdsByCommandLine.return_value = ['4242']
    diskspdVMScript = f'{diskspdLogs}\\{run.diskspdScript}'
    expectedArgs = f'-DiskSpdExePath `"{exePath}`" -TestBaseDir `"{diskspdLogs}`" '
    expectedArgs = (
        f'{expectedArgs} {workload.cfg.taskArgs}'
        if workload.cfg.taskArgs else expectedArgs
    )

    result = workload.workload._StartDiskSpd(run, localScript)

    assert (result == (success, ('' if success else stderr)))
    workload.winVM.EnsurePath.assert_called_once_with(
        f'$env:HOMEDRIVE\\{run.taskName}',
    )
    workload.winVM.SendFile.assert_called_once_with(
        sourceFilePath=localScript,
        destFilePath=diskspdVMScript,
        verify=True,
    )
    workload.winVM.RegisterAndStartTask.assert_called_once_with(
        taskName=run.taskName,
        scriptPath=diskspdVMScript,
        args=expectedArgs,
    )
    if success:
        workload.winVM.FindProcessIdsByCommandLine.assert_called_once_with(
            procName=workload.cfg.diskspdExe,
            commandLineContains=run.runId,
        )
    else:
        workload.winVM.FindProcessIdsByCommandLine.assert_not_called()


def test__StartDiskSpd_ReturnsFalseWhenSchedulerOutputUnexpected(
    workload: WorkloadContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        workload.workload, '_EnsureDiskSpdInstalled',
        mock.Mock(return_value='C:\\Tools\\stress-tool.exe'),
    )
    workload.winVM.EnsurePath.return_value = 'C:\\DiskSpd\\diskspd--stress.ps1'
    workload.winVM.SendFile.return_value = True
    workload.winVM.RegisterAndStartTask.return_value = CmdRes(
        'unexpected-output\n', '', 0, True,
    )

    result = workload.workload._StartDiskSpd(
        NewRunContext(), Path('/local/diskspd--stress.ps1'),
    )

    assert (result == (
        False, "Unexpected scheduler output: 'unexpected-output\\n'",
    ))


def _MockDiskSpdStartedUpToVerification(workload: WorkloadContext, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        workload.workload, '_EnsureDiskSpdInstalled',
        mock.Mock(return_value='C:\\Tools\\stress-tool.exe'),
    )
    workload.winVM.EnsurePath.return_value = 'C:\\DiskSpd\\Logs'
    workload.winVM.SendFile.return_value = True
    workload.winVM.RegisterAndStartTask.return_value = CmdRes(
        'task-start-accepted\n', '', 0, True,
    )


def test__StartDiskSpd_ReturnsFalseWhenProcessLookupFails(
    workload: WorkloadContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _MockDiskSpdStartedUpToVerification(workload, monkeypatch)
    sleep = mock.Mock()
    monkeypatch.setattr(MUT.time, 'sleep', sleep)
    workload.winVM.FindProcessIdsByCommandLine.return_value = None

    result = workload.workload._StartDiskSpd(
        NewRunContext(), Path('/local/diskspd--stress.ps1'),
    )

    assert (result == (False, 'Unable to verify diskspd process in guest'))
    workload.winVM.FindProcessIdsByCommandLine.assert_called_once()
    sleep.assert_not_called()


def test__StartDiskSpd_ReturnsFalseWhenProcessNeverStarts(
    workload: WorkloadContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _MockDiskSpdStartedUpToVerification(workload, monkeypatch)
    sleep = mock.Mock()
    monkeypatch.setattr(MUT.time, 'sleep', sleep)
    workload.winVM.FindProcessIdsByCommandLine.return_value = []
    workload.winVM.GetTaskLastResult.return_value = None

    result = workload.workload._StartDiskSpd(
        NewRunContext(), Path('/local/diskspd--stress.ps1'),
    )

    assert (result == (False, 'DiskSpd process did not start in guest'))
    assert (workload.winVM.FindProcessIdsByCommandLine.call_count == 5)
    assert (sleep.call_count == 5)
    workload.winVM.GetTaskLastResult.assert_called_once_with(
        NewRunContext().taskName,
    )


def test__StartDiskSpd_ReturnsTrueWhenTaskCompletesBeforeFirstPoll(
    workload: WorkloadContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _MockDiskSpdStartedUpToVerification(workload, monkeypatch)
    sleep = mock.Mock()
    monkeypatch.setattr(MUT.time, 'sleep', sleep)
    workload.winVM.FindProcessIdsByCommandLine.return_value = []
    workload.winVM.GetTaskLastResult.return_value = 0
    run = NewRunContext()

    result = workload.workload._StartDiskSpd(
        run, Path('/local/diskspd--stress.ps1'),
    )

    assert (result == (True, ''))
    workload.winVM.GetTaskLastResult.assert_called_once_with(run.taskName)


def test__StartDiskSpd_ReturnsFalseWhenTaskExitsWithErrorBeforeFirstPoll(
    workload: WorkloadContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _MockDiskSpdStartedUpToVerification(workload, monkeypatch)
    sleep = mock.Mock()
    monkeypatch.setattr(MUT.time, 'sleep', sleep)
    workload.winVM.FindProcessIdsByCommandLine.return_value = []
    workload.winVM.GetTaskLastResult.return_value = 1

    result = workload.workload._StartDiskSpd(
        NewRunContext(), Path('/local/diskspd--stress.ps1'),
    )

    assert (result == (
        False, 'DiskSpd task exited with code 1 before a process was observed',
    ))


def test__StartDiskSpd_ReturnsFalseWhenMultipleProcessesFound(
    workload: WorkloadContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _MockDiskSpdStartedUpToVerification(workload, monkeypatch)
    sleep = mock.Mock()
    monkeypatch.setattr(MUT.time, 'sleep', sleep)
    workload.winVM.FindProcessIdsByCommandLine.return_value = ['1234', '5678']

    result = workload.workload._StartDiskSpd(
        NewRunContext(), Path('/local/diskspd--stress.ps1'),
    )

    assert (result == (
        False, 'Found 2 diskspd processes triggered, more than 1',
    ))
    workload.winVM.FindProcessIdsByCommandLine.assert_called_once()
    sleep.assert_not_called()


def test__StartDiskSpd_RetriesUntilProcessFound(
    workload: WorkloadContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _MockDiskSpdStartedUpToVerification(workload, monkeypatch)
    sleep = mock.Mock()
    monkeypatch.setattr(MUT.time, 'sleep', sleep)
    workload.winVM.FindProcessIdsByCommandLine.side_effect = [[], [], ['4242']]

    result = workload.workload._StartDiskSpd(
        NewRunContext(), Path('/local/diskspd--stress.ps1'),
    )

    assert (result == (True, ''))
    assert (workload.winVM.FindProcessIdsByCommandLine.call_count == 3)
    assert (sleep.call_count == 2)


def test_StopDiskSpd_DelegatesToStopProcessByCommandLineUsingRunId(
    workload: WorkloadContext,
) -> None:
    workload.winVM.StopProcessByCommandLine.return_value = True
    run = NewRunContext()

    assert (workload.workload.StopDiskSpd(run) is True)
    workload.winVM.StopProcessByCommandLine.assert_called_once_with(
        procName=workload.cfg.diskspdExe,
        commandLineContains=run.runId,
    )


def test_StopDiskSpd_ReturnsFalseWhenStopFails(
    workload: WorkloadContext,
) -> None:
    workload.winVM.StopProcessByCommandLine.return_value = False

    assert (workload.workload.StopDiskSpd(NewRunContext()) is False)


def test_DeleteDiskSpdTask_DelegatesToWinVM(workload: WorkloadContext) -> None:
    workload.winVM.StopAndUnregisterTask.return_value = True
    run = NewRunContext()

    assert (workload.workload.DeleteDiskSpdTask(run) is True)
    workload.winVM.StopAndUnregisterTask.assert_called_once_with(
        taskName=run.taskName,
    )


def test_CleanupDiskSpd_DelegatesToWinVM(workload: WorkloadContext) -> None:
    workload.winVM.RemoveDirectory.return_value = True
    run = NewRunContext()

    assert (workload.workload.CleanupDiskSpd(run) is True)
    workload.winVM.RemoveDirectory.assert_called_once_with(run.diskspdDir)


def test_RunDiskSpd_GeneratesUniqueRunContextPerCall(
    workload: WorkloadContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    startDiskSpd = mock.Mock(return_value=(True, ''))
    monkeypatch.setattr(workload.workload, '_StartDiskSpd', startDiskSpd)

    (_, firstRun) = workload.workload.RunDiskSpd(Path('/local/script.ps1'))
    (_, secondRun) = workload.workload.RunDiskSpd(Path('/local/script.ps1'))

    assert isinstance(firstRun, MUT._RunContext)
    assert (firstRun.taskName.startswith(f'{workload.cfg.taskName}-'))
    assert (firstRun.diskspdDir.startswith(f'{workload.cfg.diskspdDir}-'))
    assert (firstRun.diskspdScript.startswith('diskspd--stress-'))
    assert (firstRun != secondRun)


def test_RunDiskSpd_ReturnsTrueAndRunOnSuccess(
    workload: WorkloadContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scriptPath = Path('/local/diskspd--stress.ps1')
    startDiskSpd = mock.Mock(return_value=(True, ''))
    monkeypatch.setattr(workload.workload, '_StartDiskSpd', startDiskSpd)

    (success, run) = workload.workload.RunDiskSpd(scriptPath)

    assert (success is True)
    (calledRun, calledScriptPath) = startDiskSpd.call_args.args
    assert (calledRun is run)
    assert (calledScriptPath == scriptPath)


def test_RunDiskSpd_ReturnsFalseAndRunWhenStartFails(
    workload: WorkloadContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        workload.workload, '_StartDiskSpd', mock.Mock(return_value=(False, 'boom')),
    )

    (success, run) = workload.workload.RunDiskSpd(Path('/local/script.ps1'))

    assert (success is False)
    assert isinstance(run, MUT._RunContext)


def test_RunDiskSpd_ReturnsFalseAndRunOnUnexpectedException(
    workload: WorkloadContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        workload.workload, '_StartDiskSpd', mock.Mock(side_effect=RuntimeError('boom')),
    )

    (success, run) = workload.workload.RunDiskSpd(Path('/local/script.ps1'))

    assert (success is False)
    assert isinstance(run, MUT._RunContext)
