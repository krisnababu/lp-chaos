'''
DiskSpd disk I/O stress workload for a Windows guest VM.

Installs DiskSpd on the VM, uploads and runs its driver script as a
scheduled task, and manages the workload's start/stop/cleanup lifecycle,
built on top of `WindowsGuestOps`.
'''
import dataclasses
import logging
from pathlib import Path
from pathlib import PureWindowsPath
from uuid import uuid4
import time

from libs.OpenShift.LP.Virt.VM.VM import VM
from libs.OpenShift.LP.Virt.Resources import VirtualMachine
from libs.CustomTypes import NamedDict
from libs.Utils.WindowsGuestOps import WindowsGuestOps

logs = logging.getLogger(__name__)


@dataclasses.dataclass(frozen=True)
class _RunContext:
    '''Per-run identifiers, generated fresh by each `RunDiskSpd()` call.'''
    runId: str
    taskName: str
    diskspdScript: str
    diskspdDir: str


class DiskSpdWorkload:
    '''
    Manages the DiskSpd stress workload's install, run, and teardown on a VM.

    `RunDiskSpd()` generates a fresh unique task name, script name, and
    install/log directory for the run, installs DiskSpd if missing, uploads
    its driver script, and starts it as a scheduled task. It returns a
    `(success, run)` tuple; the caller owns the run's lifetime and is
    responsible for calling `StopDiskSpd()`, `DeleteDiskSpdTask()`, and
    `CleanupDiskSpd()` (each takes the same `run`) to tear it down. Safe to
    call concurrently on the same instance, since no per-run state is stored
    on `self`.
    '''

    def __init__(
        self,
        vm: VM,
        fxtCfg: NamedDict,
    ) -> None:
        '''
        :param vm:
            Existing `VM` wrapper (e.g. `fxtVM.vmList[0]`), reused as-is.
            Building a new `VM`/SSH key here instead would risk a mismatch:
            if the guest's SSH key was auto-generated (no key configured),
            that generated key lives only on this `VM` instance, not in
            `fxtCfg` — re-deriving a key from `fxtCfg` would silently pick
            an unrelated (and guest-untrusted) key.
        :param fxtCfg:
            Fixture configuration. DiskSpd settings are read from
            `fxtCfg.testPars.WinStress`.
        '''
        self.vm = vm
        self.winVM = WindowsGuestOps(self.vm)
        self.cfg = NamedDict(
            **(fxtCfg.testPars.get('WinStress', {}) or {})
        )

    def RebootAndVerify(
        self, attempts: int = 20, pollIntervalSec: int = 20,
    ) -> bool:
        '''
        Reboot the guest and confirm an actual OS reboot occurred.

        A Ready-condition False->True cycle alone doesn't prove the guest
        rebooted: a WinRM/connectivity interruption can produce the same
        cycle. This additionally compares the guest's boot timestamp from
        before and after, so the cluster's Ready condition is used only to
        know when the guest is reachable again, not as proof of a reboot.

        :param attempts:         Maximum number of Ready-condition polls.
        :param pollIntervalSec:  Seconds to wait between polls.

        :return:
            True if the guest became ready again and its boot timestamp
            changed; False if the reboot command failed, the guest never
            became ready again, the post-reboot boot time couldn't be
            read, or the boot timestamp is unchanged (no real reboot).
        '''
        bootBefore = self.winVM.GetBootTime()
        if bootBefore is None:
            logs.error('Unable to read boot time before reboot')
            return False
        if not self.winVM.Reboot():
            logs.error('Reboot command failed')
            return False
        if not VirtualMachine.waitUntilRebooted(
            oc=self.vm.cli.oc,
            vmName=self.vm.name,
            ns=self.vm.namespace,
            attempts=attempts,
            pollIntervalSec=pollIntervalSec,
        ):
            logs.error('Guest did not become ready again after reboot')
            return False
        bootAfter = self.winVM.GetBootTime()
        if bootAfter is None:
            logs.error('Unable to read boot time after reboot')
            return False
        if bootAfter == bootBefore:
            logs.error(
                'Guest became ready again but boot time is unchanged '
                f'({bootAfter}); no actual reboot occurred'
            )
            return False
        logs.info(f'Guest rebooted: {bootBefore} -> {bootAfter}')
        return True

    def _EnsureDiskSpdInstalled(self, run: _RunContext) -> str | None:
        '''
        Download and extract DiskSpd, verifying successful installation.

        The downloaded archive is verified against a trusted SHA-256 hash
        (`diskspdArchiveSHA256` config) before extraction, so a corrupted or
        tampered download is never extracted.

        :param run: Per-run identifiers from `RunDiskSpd()`.
        :return:    Verified executable path; `None` on failure.
        '''
        diskspdDir = run.diskspdDir
        diskspdExe = self.cfg.diskspdExe
        diskspdArchive = self.cfg.diskspdArchive
        diskspdUrl = self.cfg.diskspdUrl
        archiveSHA256 = self.cfg.get('diskspdArchiveSHA256')
        if not archiveSHA256:
            logs.error(
                'DiskSpd install requires `diskspdArchiveSHA256` to be '
                'configured for integrity verification.'
            )
            return None
        try:
            diskspdDir = self.winVM.EnsurePath(diskspdDir)
            if diskspdDir is None:
                logs.error(f'Error while ensuring: "{diskspdDir}"')
                return diskspdDir
            logs.info('Checking if DiskSpd executable already exists...')
            result = self.vm.ssh.RunPowerShell(
                    f'Get-ChildItem -Path {diskspdDir} -Filter {diskspdExe} -Recurse -File'
                    f'| Select-Object -ExpandProperty FullName'
                )
            if result.success and result.stdout.strip():
                logs.info(f'DiskSpd executable already exists: {result.stdout.strip()}')
                return result.stdout.strip()

            logs.info('DiskSpd not found, downloading...')
            result = self.winVM.DownloadUtility(
                diskspdUrl,
                diskspdDir,
            )
            if not result:
                logs.error('Failed to download DiskSpd')
                return None

            archivePath = PureWindowsPath(diskspdDir) / diskspdArchive
            logs.info('Verifying downloaded DiskSpd archive...')
            if not self.winVM.VerifyFileHash(str(archivePath), archiveSHA256):
                logs.error(f'Downloaded archive {archivePath} failed hash verification')
                return None

            logs.info('Extracting DiskSpd...')
            result = self.winVM.ExtractArchive(archivePath)
            if not result:
                logs.error(f'Failed to extract DiskSpd')
                return None

            logs.info('Verifying DiskSpd executable...')
            result = self.vm.ssh.RunPowerShell(
                f'Get-ChildItem -Path "{diskspdDir}/amd64" -Filter "{diskspdExe}" -Recurse -File'
                f'| Select-Object -ExpandProperty FullName'
            )
            if not result.success :
                logs.error(f'DiskSpd verification failed: executable not found at {diskspdDir}')
                return None
            exePath = result.stdout.strip()
            result = self.vm.ssh.RunPowerShell(
                f'Test-Path -Path "{exePath}" -PathType Leaf'
            )
            if not result.success or result.stdout.strip().lower() == 'false':
                logs.error(f'DiskSpd verification failed: executable not found at {diskspdDir}')
                return None
            logs.info('DiskSpd successfully downloaded and verified')
            return exePath
        except Exception as error:
            logs.error(f'Unexpected error downloading DiskSpd: {error}')
            return None

    def _StartDiskSpd(self, run: _RunContext, localScriptPath: Path) -> tuple[bool, str]:
        '''
        Ensure DiskSpd is installed, upload the stress script, and start it
        as a scheduled task.

        :param run:              Per-run identifiers from `RunDiskSpd()`.
        :param localScriptPath:  Local path to the DiskSpd PowerShell script
                                  to upload and run on the VM.
        :return:
            A `(success, message)` tuple:
              - success: True if the scheduled task was registered and
                         started; False otherwise.
              - message: Empty string on success, otherwise a description of
                         the failure (install, upload, or scheduler error).
        '''
        exePath = self._EnsureDiskSpdInstalled(run)
        if not exePath:
            return False, "Download Failed"

        diskspdLogs = self.winVM.EnsurePath(f'{run.diskspdDir}')
        if not diskspdLogs:
            return False, "Not able to ensure diskspd script path"
        diskspdVMScript = f"{diskspdLogs}\\{run.diskspdScript}"
        logs.info(f'Ensured diskspd script path:{diskspdVMScript}')
        if not self.winVM.SendFile(
            sourceFilePath=localScriptPath,
            destFilePath=diskspdVMScript,
            verify=True
        ):
            return False, "Trigger script upload failed"

        taskArgs = f'-DiskSpdExePath `"{exePath}`" -TestBaseDir `"{diskspdLogs}`" '
        extraArgs = self.cfg.get('taskArgs')
        taskArgs = f'{taskArgs} {extraArgs}' if extraArgs else taskArgs
        result = self.winVM.RegisterAndStartTask(
            taskName=run.taskName,
            scriptPath=diskspdVMScript,
            args=taskArgs
        )
        if not result.success:
            return False, (result.stderr or '').strip() or 'Scheduler command failed'
        if (result.stdout or '').strip() != 'task-start-accepted':
            return False, f'Unexpected scheduler output: {result.stdout!r}'

        pids = None
        for _ in range(5):
            pids = self.winVM.FindProcessIdsByCommandLine(
                procName=self.cfg.diskspdExe,
                commandLineContains=run.runId,
            )
            if pids:
                break
            if pids is None:
                break  # lookup command itself failed; retrying won't help
            time.sleep(1)  # task launched; diskspd.exe may not have started yet

        if pids is None:
            return False, f"Unable to verify diskspd process in guest"
        if not pids:
            # A short-lived run can finish before any poll above sees a
            # live process; check the task's own exit status before
            # concluding it never started.
            exitCode = self.winVM.GetTaskLastResult(run.taskName)
            if exitCode == 0:
                logs.info(
                    f'DiskSpd task {run.taskName} already completed (exit '
                    '0) before a poll observed a live process.'
                )
                return True, ''
            if exitCode is not None:
                return False, (
                    f'DiskSpd task exited with code {exitCode} before a '
                    'process was observed'
                )
            return False, 'DiskSpd process did not start in guest'
        if len(pids) > 1:
            return False, f'Found {len(pids)} diskspd processes triggered, more than 1'
        logs.info(f'Found diskspd process triggered pid: {pids}')
        return True, ''

    def StopDiskSpd(self, run: _RunContext) -> bool:
        '''
        Stop this run's DiskSpd process, if any.

        Identifies the process by this run's unique run ID embedded in its
        command line (via the per-run test file path), so concurrent runs
        on the same VM are never affected by each other's cleanup.

        :param run: Per-run identifiers from `RunDiskSpd()`.
        :return:    True if this run's process was stopped, or was not
                    running (nothing to stop); False on error.
        '''
        return self.winVM.StopProcessByCommandLine(
            procName=self.cfg.diskspdExe,
            commandLineContains=run.runId,
        )

    def DeleteDiskSpdTask(self, run: _RunContext) -> bool:
        '''
        Delete the DiskSpd scheduled task if it exists.

        :param run: Per-run identifiers from `RunDiskSpd()`.
        '''
        return self.winVM.StopAndUnregisterTask(taskName=run.taskName)

    def CleanupDiskSpd(self, run: _RunContext) -> bool:
        '''
        Remove this run's DiskSpd install/log directory on the VM.

        :param run: Per-run identifiers from `RunDiskSpd()`.
        :return:    True if the directory was removed or already absent;
                    False on error.
        '''
        return self.winVM.RemoveDirectory(run.diskspdDir)

    def RunDiskSpd(self, localScriptPath: Path) -> tuple[bool, _RunContext]:
        '''
        Start the DiskSpd workload as a scheduled task.

        Generates a fresh run ID for this invocation's task name, script
        name, and install/log directory, then triggers DiskSpd. Each call is
        self-contained and safe to run concurrently with other
        `RunDiskSpd()` calls on the same instance. Does not clean up: the
        caller must pass the returned `run` to `StopDiskSpd()`,
        `DeleteDiskSpdTask()`, and `CleanupDiskSpd()` to tear it down,
        whether or not this call succeeded.

        :param localScriptPath: Script path for the task.
        :return:
            A `(success, run)` tuple: `success` is `True` if DiskSpd was
            started; `run` is this invocation's `_RunContext`, needed by the
            cleanup methods regardless of `success`.
        '''
        runId = uuid4().hex[:8]
        run = _RunContext(
            runId=runId,
            taskName=f'{self.cfg.taskName}-{runId}',
            diskspdScript=f'{Path(self.cfg.diskspdScript).stem}-{runId}.ps1',
            diskspdDir=f'{self.cfg.diskspdDir}-{runId}',
        )
        try:
            success, errorMsg = self._StartDiskSpd(run, localScriptPath)
            if not success:
                logs.error(f'Failed to start disk stress: {errorMsg}')
                return False, run
            logs.info(f'Started disk stress(diskspd) in the guest')
            return True, run
        except Exception as error:
            logs.error(f'Unexpected error while starting disk stress: {error}')
            return False, run