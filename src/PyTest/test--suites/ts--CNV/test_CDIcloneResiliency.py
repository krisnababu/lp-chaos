import logging
import time
import uuid
from collections.abc import Callable
from typing import Any

import pytest

from libs.CustomTypes import NamedDict
from libs.OpenShift.OCP.CLI.OC import OCcli
from libs.OpenShift.OCP.Resources import (
    Namespace, OwnInf, ResCfg,
)


logs = logging.getLogger()

# DataVolume phases that are an end state visible to the user.
_DV__TERMINAL = {'Succeeded', 'Failed'}
# Phases that mean the clone waits because the source is busy. The snapshot
# smart-clone flavor (e.g. gp3-csi) uses `SnapshotForSmartCloneInProgress`,
# the csi-clone flavor (e.g. ODF Ceph) uses `CSICloneInProgress`; both emit
# `CloneSourceInUse` events while waiting.
_DV__SRC__BUSY = {'CSICloneInProgress', 'SnapshotForSmartCloneInProgress'}
# Phases that mean CDI has not picked the DataVolume up yet.
_DV__UNATTENDED = {'', 'PendingPopulation'}

# The observation windows are sized so that a hung clone is clearly a hang:
# a healthy 1Gi clone finishes in well under a minute.
_PARS = NamedDict(
    pvcBoundTO='5m',    # Max. wait for the source PVC to bind.
    podGoneTO='2m',     # Max. wait for the bind Pod deletion.
    cdiGraceSec=300,    # Max. wait for CDI to pick a new DataVolume up.
    busyWaitSec=600,    # Max. wait for the source-busy blocked state.
    pollInt=30,         # Poll interval (sec.).
    queryTO=60,         # Per-query `oc` subprocess timeout (sec.).
    setupTO=360,        # Setup-call `oc` subprocess timeout (sec.).
    cleanupTO='5m',     # Teardown deletion wait, like the source-Namespace one.
    obsWinSec=900,      # Default clone end-state observation window (sec.).
    postDelWinSec=720,  # Post source-deletion observation window (sec.).
)


def _MakeNS(
    oc: OCcli,
    owned: list[tuple[OCcli, str, str]],
    namePfx: str,
) -> str:
    '''
    Create a uniquely named Namespace, tracked for the teardown.

    A unique name keeps reruns safe from leftovers; a Namespace the test
    already deleted is skipped gracefully.
    '''
    ns = f'{namePfx}-{uuid.uuid4().hex[:8]}'
    Namespace.Create(
        oc, ResCfg(meta=NamedDict(name=ns)), OwnInf(owned=owned),
    )
    logs.info('Created Namespace `%s`.', ns)
    return ns


def _ResolveSC(oc: OCcli) -> str:
    '''
    Resolve the cluster-default storage class, pinned into the manifests.

    CDI cannot resolve an unset DataVolume `storageClassName` on
    `WaitForFirstConsumer` classes and silently falls back to the slower
    host-assisted clone, so the name is always pinned explicitly. When
    several classes carry the default annotation, the most recently
    created one is used, like the platform's own PVC defaulting.
    '''
    result = oc.Run(
        'get', 'sc',
        o=(
            'jsonpath={range .items[?(@.metadata.annotations.'
            'storageclass\\.kubernetes\\.io/is-default-class=="true")]'
            '}{.metadata.creationTimestamp}{" "}{.metadata.name}{"\\n"}{end}'
        ),
        spPars={'timeout': _PARS.queryTO},
    )
    if (result.success):
        defaults = [
            line.split() for line in result.stdout.splitlines()
            if line.strip()
        ]
        if (defaults and all(len(parts) == 2 for parts in defaults)):
            newest = max(stamp for (stamp, _) in defaults)
            return min(name for (stamp, name) in defaults if (stamp == newest))
    raise RuntimeError('Could not resolve the cluster-default storage class.')


def _PVCManifest(ns: str, name: str, sc: str) -> str:
    '''Build the source PVC manifest: bare `Filesystem`, nothing written.'''
    scLine = f'  storageClassName: {sc}\n'
    return f'''apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: {name}
  namespace: {ns}
spec:
  accessModes: [ReadWriteOnce]
{scLine}  resources:
    requests:
      storage: 1Gi
'''


def _ConsumerPodManifest(ns: str, pvcName: str, podName: str) -> str:
    '''
    Build the Pod manifest that mounts the source PVC.

    On `WaitForFirstConsumer` storage classes the mount makes the PVC
    bind; in the cross-Namespace test the Pod also keeps the source busy.
    CDI's in-use detection keys on the PVC reference, so the Pod need not
    run.
    '''
    return f'''apiVersion: v1
kind: Pod
metadata:
  name: {podName}
  namespace: {ns}
spec:
  containers:
  - name: use
    image: registry.access.redhat.com/ubi9/ubi9-minimal:latest
    command: ["sleep", "3600"]
    volumeMounts:
    - mountPath: /data
      name: src
  volumes:
  - name: src
    persistentVolumeClaim:
      claimName: {pvcName}
'''


def _DVManifest(
    ns: str,
    name: str,
    srcNS: str,
    srcPVC: str,
    sc: str,
    volumeMode: str = '',
) -> str:
    '''
    Build a PVC-clone DataVolume manifest with default settings.

    The bind-immediate annotation is mandatory on `WaitForFirstConsumer`
    storage classes: without it the populator silently waits for a consumer
    and the clone never starts. An empty `volumeMode` lets the storage
    profile default apply — the CNV-103134 trigger.
    '''
    scLine = f'    storageClassName: {sc}\n'
    volumeModeLine = (
        f'    volumeMode: {volumeMode}\n' if volumeMode else ''
    )
    return f'''apiVersion: cdi.kubevirt.io/v1beta1
kind: DataVolume
metadata:
  name: {name}
  namespace: {ns}
  annotations:
    cdi.kubevirt.io/storage.bind.immediate.requested: "true"
spec:
  source:
    pvc:
      namespace: {srcNS}
      name: {srcPVC}
  storage:
    accessModes: [ReadWriteOnce]
{scLine}    resources:
      requests:
        storage: 1Gi
{volumeModeLine}'''


def _Apply(oc: OCcli, resYAML: str) -> None:
    '''Apply a resource manifest, failing the test if creation fails.'''
    (phase, result, _) = oc.NewRes(resYAML)
    assert result.success, f'Resource creation failed at `{phase.name}`.'


def _WaitPVCbound(oc: OCcli, pvcName: str, timeout: str) -> bool:
    '''Wait for a PVC to bind, returning whether it is `Bound`.'''
    result = oc.Run(
        'wait', f'PersistentVolumeClaim/{pvcName}',
        **{'for': 'jsonpath={.status.phase}=Bound'}, timeout=timeout,
        spPars={'timeout': _PARS.setupTO},
    )
    return result.success


def _GetDVphase(oc: OCcli, dvName: str) -> str | None:
    '''Get the DataVolume phase: `None` when the query fails, else `''` unset.'''
    result = oc.Run(
        'get', 'dv', dvName, o='jsonpath={.status.phase}',
        spPars={'timeout': _PARS.queryTO},
    )
    if (not result.success):
        return None
    return result.stdout.strip()


def _WaitDVphase(
    oc: OCcli,
    dvName: str,
    phases: set[str],
    timeoutSec: int,
    inSet: bool = True,
) -> tuple[bool, str | None]:
    '''
    Wait until the DataVolume phase enters (or, with `inSet=False`, leaves)
    the given set.

    :return:    (`reached`, `phase`) tuple: whether the condition was met,
                and the last seen phase (`None` when unreadable).
    '''
    deadline = time.monotonic() + timeoutSec
    phase = _GetDVphase(oc, dvName)
    while (
        (phase is None) or
        ((phase not in phases) if inSet else (phase in phases))
    ):
        remTO = deadline - time.monotonic()
        if (remTO <= 0):
            break
        time.sleep(min(_PARS.pollInt, remTO))
        phase = _GetDVphase(oc, dvName)
    reached = (
        (phase is not None) and
        ((phase in phases) if inSet else (phase not in phases))
    )
    return (reached, phase)


def _GetSrcPodRestarts(oc: OCcli) -> int | None:
    '''
    Get the highest restart count among the clone source Pods.

    The host-assisted clone names its source Pod `<PVC-UID>-source-pod`;
    an absent Pod reads as `0`, a failed or unparseable query as `None`.
    '''
    result = oc.Run(
        'get', 'pods', o='jsonpath={.items[*].metadata.name}',
        spPars={'timeout': _PARS.queryTO},
    )
    if not result.success:
        return None
    restarts = 0
    for pod in [
        name for name in result.stdout.split()
        if name.endswith('-source-pod')
    ]:
        result = oc.Run(
            'get', 'pod', pod,
            o='jsonpath={.status.containerStatuses[0].restartCount}',
            spPars={'timeout': _PARS.queryTO},
        )
        if (not result.success):
            return None
        try:
            restarts = max(restarts, int(result.stdout.strip() or 0))
        except ValueError:
            return None
    return restarts


def _GetTargetVolumeMode(oc: OCcli, dvName: str) -> str | None:
    '''
    Get the target PVC `volumeMode`; the target PVC carries the
    DataVolume's name.
    '''
    result = oc.Run(
        'get', 'pvc', dvName, o='jsonpath={.spec.volumeMode}',
        spPars={'timeout': _PARS.queryTO},
    )
    return result.stdout.strip() if result.success else None


def _GetDVconditions(oc: OCcli, dvName: str) -> str | None:
    '''
    Get the DataVolume condition reasons and messages, so a recorded end
    state can be verified against its cause.
    '''
    result = oc.Run(
        'get', 'dv', dvName,
        o=(
            'jsonpath={range .status.conditions[*]}{.reason}: {.message}'
            '{"\\n"}{end}'
        ),
        spPars={'timeout': _PARS.queryTO},
    )
    if (not result.success):
        return None
    return '; '.join(
        line for line in result.stdout.splitlines()
        if (line.strip(' :'))
    ).strip()


def _ObserveDV(
    oc: OCcli,
    dvName: str,
    winSec: int,
    trackRestarts: bool = True,
) -> NamedDict:
    '''
    Observe the DataVolume until it reaches a terminal phase or the window
    closes, collecting the phase history, source Pod restarts, the target
    PVC `volumeMode`, and the conditions.

    In the cross-Namespace scenario the clone freezes before the
    host-assisted stage, so no source Pod ever exists: pass
    `trackRestarts=False` to keep the count `unknown` instead of a
    misleading measured zero.

    :return:    `NamedDict` result for `_RecordOutcome()`; its `inconclusive`
                is set when the final phase query failed.
    '''
    (history, restarts, readFails) = ([], None, 0)
    startAt = time.monotonic()
    phase = _GetDVphase(oc, dvName)
    phaseAt = time.monotonic()
    lastPhase = phase
    if (phase is not None):
        history.append(f'{phase}@{round(phaseAt - startAt)}s')
    else:
        readFails += 1
    deadline = time.monotonic() + winSec
    while ((phase is None) or (phase not in _DV__TERMINAL)):
        remTO = deadline - time.monotonic()
        if (remTO <= 0):
            break
        time.sleep(min(_PARS.pollInt, remTO))
        if (trackRestarts):
            newRestarts = _GetSrcPodRestarts(oc)
            if (newRestarts is not None):
                restarts = (
                    newRestarts if (restarts is None)
                    else max(restarts, newRestarts)
                )
        phase = _GetDVphase(oc, dvName)
        phaseAt = time.monotonic()
        if (phase is None):
            readFails += 1
        elif (phase != lastPhase):
            history.append(f'{phase}@{round(phaseAt - startAt)}s')
            lastPhase = phase
        logs.info(
            'DataVolume `%s`: phase `%s`, source Pod restarts %s.',
            dvName,
            ('unreadable' if (phase is None) else (phase or '<unset>')),
            ('unknown' if (restarts is None) else restarts),
        )
    if (trackRestarts):
        newRestarts = _GetSrcPodRestarts(oc)
        if (newRestarts is not None):
            restarts = (
                newRestarts if (restarts is None)
                else max(restarts, newRestarts)
            )
    obsSec = round(phaseAt - startAt)
    return NamedDict(
        phase=('unreadable' if (phase is None) else phase),
        history=history, restarts=restarts, obsSec=obsSec,
        inconclusive=(phase is None), readFails=readFails,
        targetVolumeMode=_GetTargetVolumeMode(oc, dvName),
        conditions=_GetDVconditions(oc, dvName),
    )


def _RecordOutcome(
    record_property: Any,
    bugID: str,
    observation: NamedDict,
) -> None:
    '''
    Record the observed outcome into the JUnit report; the test passes
    either way, so the CI stays green while the bug is open. Only a broken
    test setup fails a test.
    '''
    volumeMode = observation.targetVolumeMode or 'unknown'
    restarts = (
        str(observation.restarts) if (observation.restarts is not None)
        else 'unknown'
    )
    conditions = (
        'unknown' if (observation.conditions is None)
        else (observation.conditions or 'none')
    )
    history = ' -> '.join(observation.history) or 'none read'
    obsSec = observation.obsSec
    if (observation.inconclusive):
        outcome = (
            f'observation inconclusive: DataVolume phase unreadable '
            f'({observation.readFails} failed queries) — no clone outcome '
            f'was measured after {obsSec} sec. of observation '
            f'(phase path: {history})'
        )
    elif (observation.phase == 'Succeeded'):
        outcome = (
            f'no silent hang: clone completed after {obsSec} sec. of '
            f'observation (target volumeMode: {volumeMode})'
        )
    elif ((observation.phase == 'Failed') and observation.conditions):
        outcome = (
            f'no silent hang: clone failed with a visible error after '
            f'{obsSec} sec. of observation '
            f'(target volumeMode: {volumeMode}, conditions: {conditions})'
        )
    elif ((observation.phase == 'Failed') and (observation.conditions is None)):
        outcome = (
            f'observation inconclusive: clone failed but its error could '
            f'not be read (after {obsSec} sec. of observation, '
            f'target volumeMode: {volumeMode}, phase path: {history})'
        )
    elif (observation.phase == 'Failed'):
        outcome = (
            f'observation inconclusive: clone failed but no error details '
            f'were exposed (after {obsSec} sec. of observation, '
            f'target volumeMode: {volumeMode}, phase path: {history})'
        )
    else:
        outcome = (
            f'bug present: no end state within the {obsSec} sec. '
            f'observation window; last phase `{observation.phase}` '
            f'(phase path: {history}, '
            f'target volumeMode: {volumeMode}, '
            f'conditions: {conditions}, '
            f'source Pod restarts: {restarts})'
        )
    record_property('outcome', f'{bugID}: {outcome}')
    logs.info('Recorded outcome for %s: %s', bugID, outcome)


class TestCDI():
    '''
    CDI DataVolume clone resiliency scenarios.

    The `oc` client uses the ambient `KUBECONFIG`. Every object is created
    in uniquely named Namespaces that the teardown deletes in any case.
    '''

    @pytest.mark.cnv__cdi
    def test_DefaultSettingsCloneReachesEndState(
        self,
        fxtOCcli: Callable[..., OCcli],
        record_property: Any,
    ) -> None:
        '''
        Clone a plain Filesystem PersistentVolumeClaim with all-default
        DataVolume settings, and check that the clone reaches an end state:
        it completes, or it fails with a clear error, within the observation
        window. While CNV-103134 is open, the target volume mode silently
        defaults to `Block` from the storage profile, the data copy keeps
        failing, and the DataVolume hangs in `CloneInProgress` with no
        error. The outcome is recorded, not asserted.
        '''
        oc = fxtOCcli()
        owned: list[tuple[OCcli, str, str]] = []
        try:
            sc = _ResolveSC(oc)
            ns = _MakeNS(oc, owned, 'cdi-clone-a')
            ocNS = fxtOCcli(ns=ns)

            # Source: a bare Filesystem PVC, bound via a temporary consumer
            # Pod on `WaitForFirstConsumer` storage classes. The Pod is
            # deleted before the clone so the source is free.
            _Apply(ocNS, _PVCManifest(ns, 'clone-source', sc))
            _Apply(ocNS, _ConsumerPodManifest(ns, 'clone-source', 'bind-pod'))
            assert _WaitPVCbound(ocNS, 'clone-source', _PARS.pvcBoundTO), (
                'Prerequisites not met: source PVC `clone-source` did not '
                f'bind within {_PARS.pvcBoundTO}.'
            )
            delRes = ocNS.Run(
                'delete', 'Pod', 'bind-pod',
                ignore_not_found=True, timeout=_PARS.podGoneTO, wait='true',
                spPars={'timeout': _PARS.setupTO},
            )
            assert delRes.success, 'Could not delete the bind Pod.'

            # Trigger: the clone, all-default settings.
            _Apply(
                ocNS, _DVManifest(ns, 'clone-target', ns, 'clone-source', sc),
            )

            # CDI must pick the clone up: on `WaitForFirstConsumer` storage
            # classes a DataVolume without the bind-immediate annotation
            # would sit in `PendingPopulation` forever instead.
            (pickedUp, phase) = _WaitDVphase(
                ocNS, 'clone-target', _DV__UNATTENDED, _PARS.cdiGraceSec,
                inSet=False,
            )
            assert pickedUp, (
                'Prerequisites not met: CDI did not pick up DataVolume '
                f'`clone-target` (last phase '
                f'`{"unreadable" if (phase is None) else phase}` for '
                f'{_PARS.cdiGraceSec} sec.).'
            )

            observation = _ObserveDV(ocNS, 'clone-target', _PARS.obsWinSec)
            _RecordOutcome(record_property, 'CNV-103134', observation)
        finally:
            OCcli.CleanUpRes(owned, optsDelRes={'waitTime': _PARS.cleanupTO})

    @pytest.mark.cnv__cdi
    def test_CrossNamespaceCloneReachesEndStateAfterSourceDeletion(
        self,
        fxtOCcli: Callable[..., OCcli],
        record_property: Any,
    ) -> None:
        '''
        Start a cross-Namespace clone that correctly blocks because the
        source is busy, delete the source Namespace mid-wait, and check that
        the clone reaches an end state within the observation window. While
        CNV-103133 is open, the DataVolume silently regresses and hangs with
        no error, and the real error appears only in the CDI controller
        log. The outcome is recorded, not asserted.
        '''
        oc = fxtOCcli()
        owned: list[tuple[OCcli, str, str]] = []
        try:
            sc = _ResolveSC(oc)
            srcNS = _MakeNS(oc, owned, 'cdi-clone-src')
            tgtNS = _MakeNS(oc, owned, 'cdi-clone-tgt')
            (ocSrc, ocTgt) = (fxtOCcli(ns=srcNS), fxtOCcli(ns=tgtNS))

            # Source: a busy PVC. The holder Pod both satisfies
            # `WaitForFirstConsumer` binding and keeps the source in use, so
            # the clone blocks. CDI's in-use detection keys on the Pod's PVC
            # reference, so the Pod does not have to be `Running`.
            _Apply(ocSrc, _PVCManifest(srcNS, 'clone-source', sc))
            _Apply(
                ocSrc, _ConsumerPodManifest(srcNS, 'clone-source', 'holder'),
            )
            assert _WaitPVCbound(ocSrc, 'clone-source', _PARS.pvcBoundTO), (
                'Prerequisites not met: source PVC `clone-source` did not '
                f'bind within {_PARS.pvcBoundTO}.'
            )

            # Trigger 1: the cross-Namespace clone, its volume mode matching
            # the source so this tests the deletion case, not the mode
            # mismatch of the other test.
            _Apply(
                ocTgt,
                _DVManifest(
                    tgtNS, 'clone-target', srcNS, 'clone-source', sc,
                    volumeMode='Filesystem',
                ),
            )
            (blocked, phase) = _WaitDVphase(
                ocTgt, 'clone-target', _DV__SRC__BUSY, _PARS.busyWaitSec,
            )
            assert blocked, (
                'Prerequisites not met: the clone never blocked on the '
                f'busy source (last phase '
                f'`{"unreadable" if (phase is None) else phase}` for '
                f'{_PARS.busyWaitSec} sec.). A default storage class that '
                'forces host-assisted cloning never enters the expected '
                'phases.'
            )
            logs.info(
                'Clone blocked in `%s` as expected; deleting the source '
                'Namespace.', phase,
            )

            # Trigger 2: the source project is deleted mid-wait.
            delRes = oc.Run(
                'delete', 'namespace', srcNS,
                ignore_not_found=True, timeout='5m', wait='true',
                spPars={'timeout': _PARS.setupTO},
            )
            assert delRes.success, (
                f'Could not delete the source Namespace `{srcNS}`.'
            )

            observation = _ObserveDV(
                ocTgt, 'clone-target', _PARS.postDelWinSec,
                trackRestarts=False,
            )
            _RecordOutcome(record_property, 'CNV-103133', observation)
        finally:
            OCcli.CleanUpRes(owned, optsDelRes={'waitTime': _PARS.cleanupTO})
