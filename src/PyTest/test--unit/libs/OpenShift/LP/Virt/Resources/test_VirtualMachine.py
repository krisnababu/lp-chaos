from unittest import mock

import pytest

import libs.OpenShift.LP.Virt.Resources.VirtualMachine as MUT
from libs.Utils.CmdExec import CmdRes


@pytest.mark.parametrize('tracked', [False, True])
@pytest.mark.parametrize('options', [
    None, {}, {'waitTime': '15m'}, {'waitCond': None},
    {'waitCond': 'condition=Ready', 'waitTime': '7m'},
])
def test_Create_ForwardsYAMLAndOptions(
    tracked: bool,
    options: dict | None,
) -> None:
    oc = mock.sentinel.oc
    resource = {'kind': 'VirtualMachine'}
    manifest = 'kind: VirtualMachine\nmetadata:\n  name: example\n'
    resCfg = mock.Mock(yaml=manifest)
    ownInf = mock.sentinel.ownInf if tracked else None
    original = dict(options) if (options is not None) else None

    with (
        mock.patch.object(MUT, '_ValResCfg') as valResCfg,
        mock.patch.object(
            MUT, '_ResCreate', return_value=resource,
        ) as resCreate,
    ):
        result = MUT.Create(oc, resCfg, ownInf, options)

    assert (result is resource)
    assert (options == original)
    valResCfg.assert_called_once_with(
        resCfg, (set(), set()), (set(), set()), 'VirtualMachine',
    )
    resCreate.assert_called_once_with(oc, manifest, ownInf, optsNewRes=options)
    assert (resCreate.call_args.kwargs['optsNewRes'] is options)


def test_Create_RejectsMissingYAMLBeforeValidation() -> None:
    resCfg = mock.Mock(yaml=None)
    with (
        mock.patch.object(MUT, '_ValResCfg') as valResCfg,
        mock.patch.object(MUT, '_ResCreate') as resCreate,
    ):
        with pytest.raises(ValueError) as caught:
            MUT.Create(mock.sentinel.oc, resCfg)

    assert (str(caught.value) == 'VirtualMachine creation requires YAML.')
    valResCfg.assert_not_called()
    resCreate.assert_not_called()


def test_Create_PropagatesValidationFailure() -> None:
    resCfg = mock.Mock(yaml='kind: Secret')
    validationError = ValueError('invalid kind')
    with (
        mock.patch.object(
            MUT, '_ValResCfg', side_effect=validationError,
        ) as valResCfg,
        mock.patch.object(MUT, '_ResCreate') as resCreate,
    ):
        with pytest.raises(ValueError) as caught:
            MUT.Create(mock.sentinel.oc, resCfg)

    assert (caught.value is validationError)
    valResCfg.assert_called_once_with(
        resCfg, (set(), set()), (set(), set()), 'VirtualMachine',
    )
    resCreate.assert_not_called()


def test_Create_PropagatesCreationFailure() -> None:
    oc = mock.sentinel.oc
    resCfg = mock.Mock(yaml='kind: VirtualMachine')
    ownInf = mock.sentinel.ownInf
    options = {'waitTime': '15m'}
    creationError = RuntimeError('creation failed')
    with (
        mock.patch.object(MUT, '_ValResCfg') as valResCfg,
        mock.patch.object(
            MUT, '_ResCreate', side_effect=creationError,
        ) as resCreate,
    ):
        with pytest.raises(RuntimeError) as caught:
            MUT.Create(oc, resCfg, ownInf, options)

    assert (caught.value is creationError)
    valResCfg.assert_called_once_with(
        resCfg, (set(), set()), (set(), set()), 'VirtualMachine',
    )
    resCreate.assert_called_once_with(
        oc, resCfg.yaml, ownInf, optsNewRes=options,
    )


def test_GetDV_ResolvesRootDiskAmongMultipleDisksAndReturnsItsDataVolume() -> None:
    oc = mock.Mock(name='oc')
    rootDiskFound = CmdRes('dv-root\n', '', 0, True)
    dvFound = CmdRes('dv-root\n', '', 0, True)
    oc.Run.side_effect = [rootDiskFound, dvFound]

    assert (MUT.getDV(oc, 'my-vm', 'my-ns') == 'dv-root')
    assert (oc.Run.call_args_list == [
        mock.call(
            'get', 'vm', 'my-vm',
            o=(
                'jsonpath={.spec.template.spec.domain.devices.disks'
                '[?(@.bootOrder==1)].name}'
            ),
            n='my-ns',
        ),
        mock.call(
            'get', 'vm', 'my-vm',
            o=(
                'jsonpath={.spec.template.spec.volumes'
                '[?(@.name=="dv-root")].dataVolume.name}'
            ),
            n='my-ns',
        ),
    ])


def test_GetDV_ReturnsNoneWhenRootDiskLookupFails() -> None:
    oc = mock.Mock(name='oc')
    oc.Run.return_value = CmdRes('', 'boom', 1, False)

    assert (MUT.getDV(oc, 'my-vm', 'my-ns') is None)
    oc.Run.assert_called_once()


def test_GetDV_ReturnsNoneWhenNoDiskHasBootOrderOne() -> None:
    oc = mock.Mock(name='oc')
    oc.Run.return_value = CmdRes('', '', 0, True)

    assert (MUT.getDV(oc, 'my-vm', 'my-ns') is None)
    oc.Run.assert_called_once()


def test_GetDV_ReturnsNoneWhenDataVolumeLookupFails() -> None:
    oc = mock.Mock(name='oc')
    rootDiskFound = CmdRes('dv-root\n', '', 0, True)
    dvFailed = CmdRes('', 'boom', 1, False)
    oc.Run.side_effect = [rootDiskFound, dvFailed]

    assert (MUT.getDV(oc, 'my-vm', 'my-ns') is None)
    assert (oc.Run.call_count == 2)


def test_GetPVC_ReturnsStrippedPersistentVolumeNameOnSuccess() -> None:
    oc = mock.Mock(name='oc')
    oc.Run.return_value = CmdRes('my-pv\n', '', 0, True)

    assert (MUT.getPVC(oc, 'my-dv', 'my-ns') == 'my-pv')
    oc.Run.assert_called_once_with(
        'get', 'pvc', 'my-dv',
        o='jsonpath={.spec.volumeName}',
        n='my-ns',
    )


def test_GetPVC_ReturnsNoneWhenCommandFails() -> None:
    oc = mock.Mock(name='oc')
    oc.Run.return_value = CmdRes('', 'boom', 1, False)

    assert (MUT.getPVC(oc, 'my-dv', 'my-ns') is None)


def test_GetPVPoolImage_ReturnsPoolAndImageNameOnSuccess() -> None:
    oc = mock.Mock(name='oc')
    oc.Run.return_value = CmdRes('my-pool,my-image\n', '', 0, True)

    assert (MUT.getPVPoolImage(oc, 'my-pv', 'my-ns') == ['my-pool', 'my-image'])
    oc.Run.assert_called_once_with(
        'get', 'pv', 'my-pv',
        o=(
            'jsonpath={.spec.csi.volumeAttributes.pool},'
            '{.spec.csi.volumeAttributes.imageName}'
        ),
        n='my-ns',
    )


def test_GetPVPoolImage_ReturnsNoneWhenCommandFails() -> None:
    oc = mock.Mock(name='oc')
    oc.Run.return_value = CmdRes('', 'boom', 1, False)

    assert (MUT.getPVPoolImage(oc, 'my-pv', 'my-ns') is None)


@pytest.mark.parametrize('rawStatus,expected', [
    ('True', True),
    ('False', False),
    ('Unknown', None),
])
def test_GetVMReadyStatus_NormalizesConditionStringToBool(
    rawStatus: str,
    expected: bool | None,
) -> None:
    oc = mock.Mock(name='oc')
    oc.Run.return_value = CmdRes(f'{{"status": "{rawStatus}"}}\n', '', 0, True)

    assert (MUT.getVMReadyStatus(oc, 'my-vm', 'my-ns') is expected)
    oc.Run.assert_called_once_with(
        'get', 'vm', 'my-vm',
        o='jsonpath={.status.conditions[?(@.type=="Ready")]}',
        n='my-ns',
    )


def test_GetVMReadyStatus_ReturnsNoneWhenCommandFails() -> None:
    oc = mock.Mock(name='oc')
    oc.Run.return_value = CmdRes('', 'boom', 1, False)

    assert (MUT.getVMReadyStatus(oc, 'my-vm', 'my-ns') is None)


def test_GetVMReadyStatus_ReturnsNoneWhenConditionMissing() -> None:
    oc = mock.Mock(name='oc')
    oc.Run.return_value = CmdRes('', '', 0, True)

    assert (MUT.getVMReadyStatus(oc, 'my-vm', 'my-ns') is None)


def test_WaitUntilRebooted_ReturnsTrueWhenFullCycleObserved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    getVMReadyStatus = mock.Mock(side_effect=[True, False, False, True])
    sleep = mock.Mock()
    monkeypatch.setattr(MUT, 'getVMReadyStatus', getVMReadyStatus)
    monkeypatch.setattr(MUT.time, 'sleep', sleep)

    result = MUT.waitUntilRebooted(
        oc=mock.sentinel.oc, vmName='my-vm', ns='my-ns',
        attempts=10, pollIntervalSec=1,
    )

    assert (result is True)
    assert (getVMReadyStatus.call_count == 4)
    assert (sleep.call_args_list == [mock.call(1)] * 3)
    for call in getVMReadyStatus.call_args_list:
        assert (call == mock.call(oc=mock.sentinel.oc, vmName='my-vm', ns='my-ns'))


def test_WaitUntilRebooted_ToleratesBlankConditionDuringPolling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    oc = mock.Mock(name='oc')
    oc.Run.side_effect = [
        CmdRes('', '', 0, True),  # Ready condition not yet present.
        CmdRes('{"status": "False"}\n', '', 0, True),
        CmdRes('{"status": "True"}\n', '', 0, True),
    ]
    sleep = mock.Mock()
    monkeypatch.setattr(MUT.time, 'sleep', sleep)

    result = MUT.waitUntilRebooted(
        oc=oc, vmName='my-vm', ns='my-ns',
        attempts=10, pollIntervalSec=1,
    )

    assert (result is True)
    assert (oc.Run.call_count == 3)
    assert (sleep.call_args_list == [mock.call(1)] * 2)


def test_WaitUntilRebooted_ReturnsFalseWhenNeverGoesReadyAgain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    getVMReadyStatus = mock.Mock(return_value=False)
    sleep = mock.Mock()
    monkeypatch.setattr(MUT, 'getVMReadyStatus', getVMReadyStatus)
    monkeypatch.setattr(MUT.time, 'sleep', sleep)

    result = MUT.waitUntilRebooted(
        oc=mock.sentinel.oc, vmName='my-vm', ns='my-ns',
        attempts=3, pollIntervalSec=1,
    )

    assert (result is False)
    assert (getVMReadyStatus.call_count == 3)
    assert (sleep.call_count == 3)


def test_WaitUntilRebooted_ReturnsFalseWhenRebootNeverDetected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    getVMReadyStatus = mock.Mock(return_value=True)
    sleep = mock.Mock()
    monkeypatch.setattr(MUT, 'getVMReadyStatus', getVMReadyStatus)
    monkeypatch.setattr(MUT.time, 'sleep', sleep)

    result = MUT.waitUntilRebooted(
        oc=mock.sentinel.oc, vmName='my-vm', ns='my-ns',
        attempts=3, pollIntervalSec=1,
    )

    assert (result is False)
    assert (getVMReadyStatus.call_count == 3)
