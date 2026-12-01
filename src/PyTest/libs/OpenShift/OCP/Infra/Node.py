'''OpenShift Node wrapper with host access and kubelet control.'''
import json
import logging
from typing import Optional

from libs.OpenShift.OCP.CLI.OC import OCcli
from libs.Utils.CmdExec import CmdRes


logs = logging.getLogger(__name__)


class Node:
    '''
    Wrapper around an OpenShift `Node` resource.

    Host commands run through the Node's `machine-config-daemon` Pod
    (privileged, host root at `/rootfs`).
    '''

    def __init__(self, name: str, oc: Optional[OCcli] = None) -> None:
        '''
        :param name:
            Node resource name.
        :param oc:
            Optional `OCcli` instance. If `None`, a default instance is
            created.
        '''
        self.name = name
        self.oc = oc or OCcli()

    def RunOnHost(self, cmd: str, cmdTO: int = 60) -> CmdRes:
        '''
        Run a shell command on the Node host via its `machine-config-daemon`
        Pod: `oc exec <pod> -c machine-config-daemon -- chroot /rootfs sh -c`.

        The Node's kubelet must be running. The command runs exactly once,
        without an executor retry, so it may be non-idempotent. The
        `machine-config-daemon` Pod can be briefly replaced while the MCO
        rolls out a new machine config. Should NOT be used to execute a
        command to stop `kubelet`, use `oc debug` instead (see
        `TempStopKubelet()`).

        :param cmd:     Shell command to run on the host.
        :param cmdTO:   Timeout (in sec.) for the command (default: `60`).

        :return:        The `CmdRes` of the `oc exec` command.

        :raises ValueError:     The `cmdTO` is invalid.
        :raises RuntimeError:   No `machine-config-daemon` Pod on this Node.
        '''
        if (
            not isinstance(cmdTO, int) or
            isinstance(cmdTO, bool) or
            (cmdTO <= 0)
        ): raise ValueError('The `cmdTO` must be a positive integer.')
        nsMCO = 'openshift-machine-config-operator'
        found = self.oc.Run(
            'get',
            'Pods',
            n=nsMCO,
            l='k8s-app=machine-config-daemon',
            field_selector=f'spec.nodeName={self.name}',
            o='jsonpath={.items[0].metadata.name}',
        )
        if not (found.success and (mcdPod := found.stdout.strip())):
            raise RuntimeError(
                f'No `machine-config-daemon` Pod found on Node `{self.name}`.'
            )
        return self.oc.Run(
            'exec',
            mcdPod,
            '--', 'chroot', '/rootfs', 'sh', '-c', cmd,
            n=nsMCO,
            c='machine-config-daemon',
            tryMax=1,
            spPars={'timeout': cmdTO},
        )

    def TempStopKubelet(self, downMin: int, timeout: str = '10m') -> bool:
        '''
        Stop the Node's kubelet, and start it again after `downMin` minutes.

        Both run in one transient host `systemd` unit: the unit stops the
        kubelet, sleeps, then starts it again, so the restart stays pending
        and is measured from the stop. The unit is created through `oc
        debug`, not `Node.RunOnHost()`, which needs the Node's kubelet
        running, and it runs on the host: the restart happens even though
        the Node is unreachable through `oc` meanwhile. The stop is
        confirmed from the command's exit and output only.

        :param downMin:
            Minutes the kubelet stays stopped.
        :param timeout:
            Maximum time to wait for the Node to become `NotReady`
            (default: `10m`).

        :return:
            `True` if the stop and a subsequent loss of node readiness were
            confirmed. `False` if the node wasn't initially `Ready` or the stop
            couldn't be confirmed.

        :raises ValueError: The `downMin` is invalid.
        '''
        if (
            not isinstance(downMin, int) or
            isinstance(downMin, bool) or
            (downMin <= 0)
        ): raise ValueError('The `downMin` must be a positive integer.')
        # One read for the readiness and its transition time together: with
        # two separate reads, the Node could turn `NotReady` in between, so
        # the first read reports `Ready` while the second records the new
        # transition, and a later recheck would attribute that unrelated
        # transition to this stop.
        ready = self.oc.Run(
            'get',
            f'Node/{self.name}',
            o='jsonpath={.status.conditions[?(@.type=="Ready")]}',
        )
        try:
            condition = json.loads(ready.stdout or '')
            readyState = condition.get('status', '')
            transitionBefore = str(condition.get('lastTransitionTime', ''))
        except (AttributeError, ValueError):
            readyState = ''
            transitionBefore = ''
        if not (ready.success and (readyState == 'True')):
            logs.warning('Node `%s` is not Ready before the stop.', self.name)
            return False
        # `systemd-run` only starts the transient unit and returns
        # immediately: the unit stops the kubelet on its own, concurrent
        # with the debug session ending — the session completing first is
        # neither guaranteed nor needed, and the debug Pod is removed only
        # once the Node is `Ready` again. The stop is confirmed best-effort,
        # from the command's own output: `oc` prints `Starting pod/` once
        # the debug Pod is created, and `systemd-run` prints `Running as
        # unit:` once the unit starts (`Running timer as unit:` on systemd
        # before v239), so both markers plus a successful exit prove the
        # unit was created. The output of an abnormally terminated process
        # (a subprocess exception, such as the 90 sec. timeout) is
        # discarded by `CmdExec.Run`: without the markers the stop stays
        # unconfirmed. The command is not idempotent: exactly one attempt
        # is enforced with `tryMax=1`.
        debug = self.oc.Run(
            'debug',
            f'Node/{self.name}',
            '--', 'chroot', '/host', 'sh', '-c',
            rf'''
systemd-run sh -c '
    systemctl stop kubelet &&
    sleep {downMin}m &&
    systemctl start kubelet
'
            '''.strip(),
            tryMax=1,
            spPars={'timeout': 90},
        )
        debugOut = (debug.stdout or '') + (debug.stderr or '')
        unitArmed = (
            ('Running as unit:' in debugOut) or
            ('Running timer as unit:' in debugOut)
        )
        if (debug.exitStat < 0):
            # Deliberate trade-off: the unit may have been created (stop
            # and restart scheduled) with only its output lost, e.g. when
            # `oc debug` outlives the 90 sec. timeout. Without proof of the
            # armed unit the stop is not confirmed; if the unit was created,
            # it still stops and restarts the kubelet.
            logs.warning(
                'Stop command result on Node `%s` is unconfirmed: the '
                '`oc debug` output was lost. The kubelet may be stopped; '
                'if the unit was armed, it restarts after %d min.',
                self.name, downMin,
            )
            return False
        if (
            (not debug.success) or
            ('Starting pod/' not in debugOut) or
            (not unitArmed)
        ):
            logs.warning(
                'Could not run the stop command on Node `%s`.', self.name,
            )
            return False
        if not self.oc.Run(
            'wait',
            f'Node/{self.name}',
            **{'for': 'condition=Ready=Unknown'}, timeout=timeout,
        ).success:
            # The wait starts only after the `oc debug` command returns: a
            # `NotReady` period that already ended by then is invisible to
            # it. A changed transition time proves the Node was `NotReady`
            # since the stop started, so the stop is still confirmed. An
            # empty re-read is not a transition and must not confirm.
            if (not transitionBefore): return False
            transition = self.oc.Run(
                'get',
                f'Node/{self.name}',
                o=(
                    'jsonpath={.status.conditions[?(@.type=="Ready")]'
                    '.lastTransitionTime}'
                ),
            )
            if (
                (not transition.success) or
                (not (transitionAfter := transition.stdout.strip())) or
                (transitionAfter == transitionBefore)
            ): return False
        logs.info(
            'Stopped kubelet on Node `%s` for %d min.', self.name, downMin,
        )
        return True

    def WaitReady(self, timeout: str = '10m') -> bool:
        '''
        Wait for the Node to become `Ready`.

        :param timeout: Maximum time to wait (default: `10m`).

        :return:        `True` if the Node is `Ready` within the given time.
        '''
        return self.oc.Run(
            'wait',
            f'Node/{self.name}',
            **{'for': 'condition=Ready'}, timeout=timeout,
        ).success
