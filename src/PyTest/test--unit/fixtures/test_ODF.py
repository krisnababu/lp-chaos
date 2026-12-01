import dataclasses
import json
from types import SimpleNamespace
from unittest import mock

import pytest

from fixtures.libs.CommonModel import LPQE__DEF__FXT_CFG
import fixtures.ODF as MUT
from libs.CustomTypes import NamedDict
from libs.OpenShift.LP.ODF.Ceph import MDS


@pytest.fixture(name='testBoundaries', autouse=True)
def TestBoundaries(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    # Autospecced: a call to a missing `Ceph` method fails.
    cephFactory = mock.create_autospec(MUT.Ceph)
    ceph = cephFactory.return_value
    ceph.MDS = mock.create_autospec(MDS, instance=True)
    ceph.GetHealth.return_value = ('HEALTH_OK', set())
    sysModule = SimpleNamespace(
        exc_info=mock.Mock(return_value=(None, None, None)),
    )
    logs = mock.Mock()
    # The Fixture Configuration stays real: the `_DEF__FXT_CFG` defaults
    # merged with the request parameter.
    monkeypatch.setattr(MUT, 'Ceph', cephFactory)
    monkeypatch.setattr(MUT, 'sys', sysModule)
    monkeypatch.setattr(MUT, 'logs', logs)
    return SimpleNamespace(
        cephFactory=cephFactory, ceph=ceph, sysModule=sysModule, logs=logs,
    )


def test__DEF__FXT_CFG_UsesNestedCephConfiguration() -> None:
    cfg = MUT._DEF__FXT_CFG

    assert (cfg.ns == 'openshift-storage')
    assert (cfg.fxtInf.cephCfg.chkHealth is True)
    assert (cfg.fxtInf.cephCfg.timeout == {'toolsReady': '10m'})


def test__DEF__FXT_CFG_ExtendsSharedDefaults() -> None:
    cfg = MUT._DEF__FXT_CFG
    shared = LPQE__DEF__FXT_CFG
    inherited = shared.keys() - {'ns', 'fxtInf'}

    # Only `ns` and `fxtInf.cephCfg` are ODF's own values. The other defaults,
    # e.g. `kCfg` (resolved from the host at import time), are the shared
    # ones; `testPars` is an own equal object, so test parameter updates never
    # reach the shared defaults.
    assert (cfg.keys() == shared.keys())
    assert ({
        key: cfg[key] for key in inherited
    } == {
        key: shared[key] for key in inherited
    })
    assert (cfg.fxtInf.keys() == (shared.fxtInf.keys() | {'cephCfg'}))
    assert ({key: cfg.fxtInf[key] for key in shared.fxtInf} == shared.fxtInf)
    assert ('cephCfg' not in shared.fxtInf)
    assert (cfg.testPars is not shared.testPars)


@pytest.mark.parametrize(
    'field', ['cli', 'ns', 'fxtInf', 'testPars', 'storClusters'],
)
def test_FxtODF_YieldsFrozenObjectAndRestoresToolbox(
    testBoundaries: SimpleNamespace,
    field: str,
) -> None:
    request = SimpleNamespace(param={
        'kCfg': '/synthetic/config',
        'cliCfg': NamedDict(ocCfg={
            'context': 'oc-context', 'kubeconfig': '/ignored',
        }),
        'ns': 'custom-ns',
        'fxtInf': NamedDict(cephCfg=NamedDict(
            timeout=NamedDict(toolsReady='7m'),
        )),
        'testPars': NamedDict(pollInt=30),
    })
    defaultsBefore = json.dumps(MUT._DEF__FXT_CFG, sort_keys=True)
    ocFactory = mock.Mock()
    generator = MUT.FxtODF.__wrapped__(request, ocFactory)
    try:
        context = next(generator)
        assert isinstance(context, MUT.FxtObjODF)
        assert (
            {item.name for item in dataclasses.fields(context)} ==
            {'cli', 'ns', 'fxtInf', 'testPars', 'storClusters'}
        )
        assert (context.storClusters == [testBoundaries.ceph])
        # The request parameter is merged over the defaults: the unset
        # `chkHealth` keeps its default.
        assert (context.fxtInf.cephCfg == {
            'chkHealth': True, 'timeout': {'toolsReady': '7m'},
        })
        assert (context.testPars == {'pollInt': 30})
        assert (context.cli.oc is ocFactory.return_value)
        assert (context.ns == 'custom-ns')
        ocFactory.assert_called_once_with(
            ns='custom-ns', context='oc-context',
            kubeconfig='/synthetic/config',
        )
        testBoundaries.cephFactory.assert_called_once_with(
            'custom-ns', oc=ocFactory.return_value,
        )
        testBoundaries.ceph.EnableToolbox.assert_called_once_with(timeout='7m')
        testBoundaries.ceph.GetHealth.assert_called_once_with()
        testBoundaries.ceph.DisableToolbox.assert_not_called()
        original = getattr(context, field)
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(context, field, object())
        assert (getattr(context, field) is original)
        with pytest.raises(StopIteration):
            next(generator)
        testBoundaries.ceph.DisableToolbox.assert_called_once_with()
        testBoundaries.logs.info.assert_called_once_with(
            'The `fxtODF` fixture teardown complete.',
        )
        # The merge leaves the defaults unchanged.
        assert (
            json.dumps(MUT._DEF__FXT_CFG, sort_keys=True) == defaultsBefore
        )
    finally:
        generator.close()


def test_FxtODF_YieldsTheStorageClustersAndKeepsDiscoveryLazy(
    testBoundaries: SimpleNamespace,
) -> None:
    ocFactory = mock.Mock()
    generator = MUT.FxtODF.__wrapped__(SimpleNamespace(), ocFactory)
    try:
        context = next(generator)
        # The `storClusters` hold the fixture's `Ceph` instance, so its
        # health and MDS operations are the cluster's own.
        assert (context.storClusters == [testBoundaries.ceph])
        # Lazy: the fixture setup performs no MDS discovery: neither the MDS
        # states, the ODF file system, nor `MDS.Discover()` is queried.
        testBoundaries.ceph.GetMDSstates.assert_not_called()
        testBoundaries.ceph.GetODFfsName.assert_not_called()
        testBoundaries.ceph.MDS.Discover.assert_not_called()
    finally:
        generator.close()


@pytest.mark.parametrize('hasRequestParam', [False, True])
def test_FxtODF_UsesDefaultConfigurationWithAbsentOrEmptyRequestParam(
    testBoundaries: SimpleNamespace,
    hasRequestParam: bool,
) -> None:
    request = SimpleNamespace(param={}) if hasRequestParam else (
        SimpleNamespace()
    )
    shared = LPQE__DEF__FXT_CFG
    ocFactory = mock.Mock()
    generator = MUT.FxtODF.__wrapped__(request, ocFactory)
    try:
        context = next(generator)
        # The shared defaults are compared by reference, not with
        # host-dependent values.
        ocFactory.assert_called_once_with(
            ns='openshift-storage',
            **{**shared.cliCfg.ocCfg, 'kubeconfig': shared.kCfg},
        )
        testBoundaries.cephFactory.assert_called_once_with(
            'openshift-storage', oc=ocFactory.return_value,
        )
        testBoundaries.ceph.EnableToolbox.assert_called_once_with(
            timeout='10m',
        )
        testBoundaries.ceph.GetHealth.assert_called_once_with()
        assert (context.ns == 'openshift-storage')
        assert (context.fxtInf == MUT._DEF__FXT_CFG.fxtInf)
        assert (context.testPars == shared.testPars)
    finally:
        generator.close()


def test_FxtODF_SkipsHealthCheckWhenDisabled(
    testBoundaries: SimpleNamespace,
) -> None:
    testBoundaries.ceph.GetHealth.return_value = ('HEALTH_ERR', {'X'})
    request = SimpleNamespace(param={
        'fxtInf': NamedDict(cephCfg=NamedDict(chkHealth=False)),
    })
    generator = MUT.FxtODF.__wrapped__(request, mock.Mock())
    try:
        assert (next(generator).storClusters == [testBoundaries.ceph])
        testBoundaries.ceph.GetHealth.assert_not_called()
    finally:
        generator.close()


def test_FxtODF_RaisesWhenUnhealthyAndRestoresToolbox(
    testBoundaries: SimpleNamespace,
) -> None:
    testBoundaries.ceph.GetHealth.return_value = (
        'HEALTH_WARN', {'MDS_SLOW_METADATA_IO', 'FS_DEGRADED'},
    )
    error = RuntimeError('primary')
    testBoundaries.sysModule.exc_info.return_value = (
        RuntimeError, error, None,
    )
    generator = MUT.FxtODF.__wrapped__(SimpleNamespace(), mock.Mock())

    with pytest.raises(
        RuntimeError,
        match=(
            r"Ceph is not `HEALTH_OK`: `HEALTH_WARN` "
            r"\['FS_DEGRADED', 'MDS_SLOW_METADATA_IO'\]."
        ),
    ): next(generator)
    testBoundaries.ceph.DisableToolbox.assert_called_once_with()


def test_FxtODF_RaisesWhenToolboxUnavailable(
    testBoundaries: SimpleNamespace,
) -> None:
    error = RuntimeError('toolbox unavailable')
    testBoundaries.ceph.EnableToolbox.side_effect = error
    testBoundaries.sysModule.exc_info.return_value = (
        RuntimeError, error, None,
    )
    generator = MUT.FxtODF.__wrapped__(SimpleNamespace(), mock.Mock())

    with pytest.raises(RuntimeError) as raised: next(generator)
    assert (raised.value is error)
    testBoundaries.ceph.GetHealth.assert_not_called()
    testBoundaries.ceph.DisableToolbox.assert_called_once_with()


def test_FxtODF_RaisesTeardownErrorWithoutPrimaryException(
    testBoundaries: SimpleNamespace,
) -> None:
    error = RuntimeError('patch failed')
    testBoundaries.ceph.DisableToolbox.side_effect = error
    generator = MUT.FxtODF.__wrapped__(SimpleNamespace(), mock.Mock())
    next(generator)

    with pytest.raises(RuntimeError) as raised: next(generator)
    assert (raised.value is error)
    testBoundaries.logs.error.assert_called_once_with(
        'Could not disable Ceph toolbox: %s', error,
    )
    testBoundaries.logs.info.assert_not_called()


def test_FxtODF_PreservesPrimaryExceptionOverTeardownError(
    testBoundaries: SimpleNamespace,
) -> None:
    testBoundaries.ceph.DisableToolbox.side_effect = RuntimeError('patch')
    primary = AssertionError('test failed')
    testBoundaries.sysModule.exc_info.return_value = (
        AssertionError, primary, None,
    )
    generator = MUT.FxtODF.__wrapped__(SimpleNamespace(), mock.Mock())
    next(generator)

    with pytest.raises(AssertionError) as raised: generator.throw(primary)
    assert (raised.value is primary)
    testBoundaries.logs.error.assert_called_once()
    testBoundaries.logs.info.assert_called_once_with(
        'The `fxtODF` fixture teardown complete.',
    )
