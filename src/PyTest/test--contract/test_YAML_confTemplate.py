'''
Contract tests for conf/VM/cfg-template--vm.yaml, not isolated Python units.

These tests intentionally read, render and parse the real template. They live
outside test--unit so its dependency-isolation boundary remains intact.
'''
import base64
from itertools import product
from pathlib import Path
from typing import Optional
from unittest import mock

from jinja2 import Environment, nodes
from jinja2.exceptions import UndefinedError
import pytest
import yaml

from fixtures.libs.VM import PresetCtx


VM_TEMPLATE = Path(__file__).parents[1] / 'conf/VM/cfg-template--vm.yaml'
VM_SOURCE = {
    's3': {
        'secretRef': 'synthetic-image-source',
        'url': 'https://example.invalid/windows.qcow2',
    },
}
SSH_PUBLIC_KEY = (
    'ssh-ed25519 '
    'AAAAC3NzaC1lZDI1NTE5AAAAISyntheticUnitTestOnly000000000 '
    'unit@example.invalid'
)
SSH_PUBLIC_KEY_B64 = base64.b64encode(SSH_PUBLIC_KEY.encode()).decode()
REQUIRED_VM_CONTEXT = {
    'vmDataVolumeSource': VM_SOURCE,
    'sshPublicKeyB64': SSH_PUBLIC_KEY_B64,
}


def Render(ctxData: dict) -> str:
    '''Render the contract subject directly, without the YAML utility.'''
    environment = Environment(keep_trailing_newline=True)
    return environment.from_string(VM_TEMPLATE.read_text()).render(ctxData)


def test_Render_VMtemplate_OrdersNativeDefaultsAndEmissionFilters() -> None:
    source = VM_TEMPLATE.read_text()
    (header, body) = source.split('apiVersion: kubevirt.io/v1', 1)
    environment = Environment()
    headerTree = environment.parse(header)
    bodyTree = environment.parse(body)
    assignments = [
        node.target.name for node in headerTree.find_all(nodes.Assign)
    ]
    firstUses = list(dict.fromkeys(
        node.name for node in bodyTree.find_all(nodes.Name)
        if ((node.ctx == 'load') and (node.name in assignments))
    ))
    assert (assignments == firstUses)
    assert (len(assignments) == len(set(assignments)))
    assert not any(
        (node.name == 'tojson') for node in headerTree.find_all(nodes.Filter)
    )
    assert not any(
        (node.name == 'string')
        for node in environment.parse(source).find_all(nodes.Filter)
    )
    emissions = [
        expression for output in bodyTree.find_all(nodes.Output)
        for expression in output.nodes
        if not isinstance(expression, nodes.TemplateData)
    ]
    assert (len(emissions) == 22)
    for expression in emissions:
        assert (isinstance(expression, nodes.Filter))
        assert (expression.name == 'tojson')
        assert (isinstance(expression.node, nodes.Name))
    lines = header.rstrip().splitlines()
    assert (len(lines[-1]) == 80)
    assert all((len(line) <= 79) for line in lines[:-1])


@pytest.mark.parametrize(
    ('annotations', 'eviction', 'selector', 'tolerations', 'tlbflush', 'probe'),
    list(product((False, True), repeat=6)),
)
def test_Render_VMtemplate_OrdersOptionalMappingsAndRetainsNativeTypes(
    annotations: bool,
    eviction: bool,
    selector: bool,
    tolerations: bool,
    tlbflush: bool,
    probe: bool,
) -> None:
    context = REQUIRED_VM_CONTEXT | {
        'vmName': 'true', 'vmNS': 'false', 'vmCpuCores': 7,
        'vmAnnotations': {'z.review': 'quoted"\n', 'a.review': 'first'}
        if annotations else {},
        'vmEvictionStrategy': 'LiveMigrate' if eviction else None,
        'vmNodeSelector': {'z.review': 'last', 'a.review': 'first'}
        if selector else {},
        'vmTolerations': [
            {'key': 'second', 'operator': 'Exists'},
            {'key': 'first', 'operator': 'Exists'},
        ] if tolerations else [],
        'vmFeatures__Hyperv_Tlbflush__Ena': tlbflush,
        'sshPublicKeyB64': '1234',
    }
    if probe:
        context['vmReadinessProbe'] = {'tcpSocket': {'port': 2222}, 'periodSeconds': 1}
    vm = yaml.safe_load(Render(context))

    def CheckKeys(value: object) -> None:
        if (isinstance(value, dict)):
            assert (list(value) == sorted(value))
            for child in value.values(): CheckKeys(child)
        elif (isinstance(value, list)):
            for child in value: CheckKeys(child)

    CheckKeys(vm)
    assert (vm['metadata']['name'] == 'true')
    assert (vm['metadata']['namespace'] == 'false')
    spec = vm['spec']['template']['spec']
    assert (type(spec['domain']['cpu']['cores']) is int)
    assert (spec['domain']['cpu']['cores'] == 7)
    dvName = vm['spec']['dataVolumeTemplates'][0]['metadata']['name']
    assert (dvName == 'true--vhd--00-system')
    assert (spec['volumes'][0]['dataVolume']['name'] == dvName)
    assert (('annotations' in vm['metadata']) is annotations)
    for (field, enabled) in (
        ('evictionStrategy', eviction), ('nodeSelector', selector),
        ('tolerations', tolerations), ('readinessProbe', probe),
    ):
        assert ((field in spec) is enabled)
    if annotations:
        assert (vm['metadata']['annotations'] == context['vmAnnotations'])
    if selector: assert (spec['nodeSelector'] == context['vmNodeSelector'])
    if tolerations: assert (spec['tolerations'] == context['vmTolerations'])
    if probe:
        assert (spec['readinessProbe'] == {
            'failureThreshold': 3, 'initialDelaySeconds': 20,
            'periodSeconds': 1, 'tcpSocket': {'port': 2222},
        })
    assert (('tlbflush' in spec['domain']['features']['hyperv']) is tlbflush)
    cloud = yaml.safe_load(spec['volumes'][1]['cloudInitNoCloud']['userData'])
    assert (cloud['write_files'][0]['content'] == '1234')


_DEF_READINESS_PROBE = {
    'failureThreshold': 3, 'initialDelaySeconds': 20,
    'periodSeconds': 5, 'tcpSocket': {'port': 5985},
}


@pytest.mark.parametrize(('mentioned', 'vmReadinessProbe', 'expected'), [
    pytest.param(False, None, None, id='not-mentioned'),
    pytest.param(True, None, _DEF_READINESS_PROBE, id='mentioned-none'),
    pytest.param(True, {}, _DEF_READINESS_PROBE, id='mentioned-empty'),
    pytest.param(
        True,
        {'periodSeconds': 1, 'tcpSocket': {'port': 2222}},
        {**_DEF_READINESS_PROBE, 'periodSeconds': 1, 'tcpSocket': {'port': 2222}},
        id='mentioned-with-values',
    ),
])
def test_Render_VMtemplate_ReadinessProbeDefaultsOnlyWhenMentioned(
    mentioned: bool,
    vmReadinessProbe: Optional[dict],
    expected: Optional[dict],
) -> None:
    context = dict(REQUIRED_VM_CONTEXT)
    if mentioned:
        context['vmReadinessProbe'] = vmReadinessProbe
    vm = yaml.safe_load(Render(context))
    spec = vm['spec']['template']['spec']
    if (expected is None):
        assert ('readinessProbe' not in spec)
    else:
        assert (spec['readinessProbe'] == expected)


@pytest.mark.parametrize('preset', [
    'modelGstOSwin', 'modelNodeHog', 'modelMigrationStorm',
])
def test_Render_VMtemplate_PreservesPresetValuesAndExplicitDVname(
    preset: str,
) -> None:
    settings = PresetCtx.modelGstOSwin | getattr(PresetCtx, preset)
    context = REQUIRED_VM_CONTEXT | settings | {
        'vmName': 'native-vm', 'vmDataVolumeName': 'explicit-system-disk',
    }
    vm = yaml.safe_load(Render(context))
    volume = vm['spec']['dataVolumeTemplates'][0]
    spec = vm['spec']['template']['spec']
    assert (volume['metadata']['name'] == 'explicit-system-disk')
    assert (spec['volumes'][0]['dataVolume']['name'] == 'explicit-system-disk')
    assert (volume['spec']['storage']['accessModes'] ==
            settings['vmStorageAccessModes'])
    assert (volume['spec']['storage']['storageClassName'] ==
            settings['vmStorageClass'])
    assert (spec['domain']['cpu']['cores'] == settings['vmCpuCores'])
    assert (type(spec['domain']['cpu']['cores']) is int)
    assert (spec['domain']['memory']['guest'] == settings['vmMemory'])
    if settings['vmEvictionStrategy']:
        assert (spec['evictionStrategy'] == settings['vmEvictionStrategy'])
    else: assert ('evictionStrategy' not in spec)


def test_Render_VMtemplate_ComposesMeaningfulDefaultsAndReferences() -> None:
    rendered = Render(REQUIRED_VM_CONTEXT)

    vm = yaml.safe_load(rendered)

    assert (vm['metadata'] == {
        'name': 'vm-img--windows',
        'namespace': 'default',
        'labels': {'usrMeta.vmGroup': 'vm-img--windows'},
    })
    dataVolume = vm['spec']['dataVolumeTemplates'][0]
    assert (dataVolume['apiVersion'] == 'cdi.kubevirt.io/v1beta1')
    assert (dataVolume['kind'] == 'DataVolume')
    assert (dataVolume['metadata']['name'] == (
        'vm-img--windows--vhd--00-system'
    ))
    assert (dataVolume['metadata']['labels']['usrMeta.volGroup'] == (
        'vm-img--windows'
    ))
    assert (dataVolume['spec']['source'] == VM_SOURCE)
    assert (dataVolume['spec']['storage']['accessModes'] == ['ReadWriteOnce'])
    assert (dataVolume['spec']['storage']['resources']['requests'] == {
        'storage': '96Gi',
    })
    assert (dataVolume['spec']['storage']['storageClassName'] == 'gp3-csi')
    assert (vm['spec']['runStrategy'] == 'Manual')
    assert (vm['spec']['template']['metadata']['labels'] == {
        'kubevirt.io/domain': 'vm-img--windows',
        'kubevirt.io/vm': 'vm-img--windows',
    })
    templateSpec = vm['spec']['template']['spec']
    assert (templateSpec['architecture'] == 'amd64')
    domain = templateSpec['domain']
    assert domain['clock']['timer']['hyperv']['present']
    assert (domain['cpu'] == {'cores': 4, 'sockets': 1, 'threads': 1})
    assert (isinstance(domain['cpu']['cores'], int))
    devices = domain['devices']
    assert not devices['autoattachPodInterface']
    assert (devices['disks'] == [
        {
            'bootOrder': 1,
            'disk': {'bus': 'virtio'},
            'name': 'vhd--00-fs-rootfs',
        },
        {
            'cdrom': {'bus': 'sata'},
            'name': 'cloud-init-disk',
        },
    ])
    assert (devices['inputs'] == [
        {'bus': 'usb', 'name': 'tablet', 'type': 'tablet'},
    ])
    assert (devices['interfaces'] == [
        {'masquerade': {}, 'model': 'virtio', 'name': 'nic--0'},
    ])
    assert devices['networkInterfaceMultiqueue']
    assert (devices['tpm'] == {})
    spinlocks = domain['features']['hyperv']['spinlocks']
    assert (spinlocks == {'enabled': True, 'spinlocks': 8191})
    assert domain['firmware']['bootloader']['efi']['secureBoot']
    assert (domain['machine']['type'] == 'q35')
    assert (domain['memory']['guest'] == '8Gi')
    assert (domain['resources'] == {
        'limits': {'memory': '8Gi'},
        'requests': {'memory': '8Gi'},
    })
    assert (templateSpec['networks'] == [{'name': 'nic--0', 'pod': {}}])
    volumes = templateSpec['volumes']
    assert (volumes[0] == {
        'dataVolume': {'name': 'vm-img--windows--vhd--00-system'},
        'name': 'vhd--00-fs-rootfs',
    })
    assert (volumes[1]['name'] == 'cloud-init-disk')
    cloudInit = yaml.safe_load(volumes[1]['cloudInitNoCloud']['userData'])
    assert (cloudInit['write_files'] == [{
        'path': r'C:\ProgramData\Scripts\Data--App--CloudBaseInit--SSH.txt',
        'encoding': 'b64',
        'content': SSH_PUBLIC_KEY_B64,
    }])
    assert (isinstance(cloudInit['write_files'][0]['content'], str))
    assert (base64.b64decode(
        cloudInit['write_files'][0]['content'], validate=True
    ).decode() == SSH_PUBLIC_KEY)

    assert (dataVolume['metadata']['name'] == volumes[0]['dataVolume']['name'])
    assert (devices['disks'][0]['name'] == volumes[0]['name'])
    assert (devices['disks'][1]['name'] == volumes[1]['name'])
    assert (
        devices['interfaces'][0]['name'] ==
        templateSpec['networks'][0]['name']
    )


def test_Render_VMtemplate_AppliesAllMeaningfulOverrides() -> None:
    source = {
        'http': {
            'url': 'https://example.invalid/image?channel="stable"',
            'extraHeaders': ['X-Synthetic: false', 'X-Null: null'],
            'secretRef': None,
        },
    }
    rendered = Render({
        'vmName': 'synthetic-vm',
        'vmNS': 'synthetic-vm-ns',
        'vmDataVolumeName': 'synthetic-dv',
        'vmDataVolumeSource': source,
        'vmStorageSize': '128Gi',
        'vmStorageClass': 'synthetic-storage',
        'vmCpuCores': 6,
        'vmMemory': '12Gi',
        'sshPublicKeyB64': SSH_PUBLIC_KEY_B64,
    })

    vm = yaml.safe_load(rendered)

    assert (vm['metadata']['name'] == 'synthetic-vm')
    assert (vm['metadata']['namespace'] == 'synthetic-vm-ns')
    assert (vm['metadata']['labels']['usrMeta.vmGroup'] == 'synthetic-vm')
    dataVolume = vm['spec']['dataVolumeTemplates'][0]
    assert (dataVolume['metadata']['name'] == 'synthetic-dv')
    assert (dataVolume['metadata']['labels']['usrMeta.volGroup'] == (
        'synthetic-vm'
    ))
    assert (dataVolume['spec']['source'] == source)
    assert (dataVolume['spec']['storage']['resources']['requests'] == {
        'storage': '128Gi',
    })
    assert (
        dataVolume['spec']['storage']['storageClassName'] ==
        'synthetic-storage'
    )
    templateSpec = vm['spec']['template']['spec']
    assert (vm['spec']['template']['metadata']['labels'] == {
        'kubevirt.io/domain': 'synthetic-vm',
        'kubevirt.io/vm': 'synthetic-vm',
    })
    assert (templateSpec['volumes'][0]['dataVolume']['name'] == 'synthetic-dv')
    domain = templateSpec['domain']
    assert (domain['cpu']['cores'] == 6)
    assert (isinstance(domain['cpu']['cores'], int))
    assert (domain['memory']['guest'] == '12Gi')
    assert (domain['resources']['limits']['memory'] == '12Gi')
    assert (domain['resources']['requests']['memory'] == '12Gi')


def test_Render_VMtemplate_DerivesDataVolumeNameFromCustomVMname() -> None:
    context = REQUIRED_VM_CONTEXT | {'vmName': 'custom-windows'}

    vm = yaml.safe_load(Render(context))

    expectedName = 'custom-windows--vhd--00-system'
    assert (vm['spec']['dataVolumeTemplates'][0]['metadata']['name'] == (
        expectedName
    ))
    assert (
        vm['spec']['template']['spec']['volumes'][0]['dataVolume']['name'] ==
        expectedName
    )


@pytest.mark.parametrize('namespace', ['123', 'true', 'null'])
def test_Render_VMtemplate_PreservesYAMLlookingNamespaceStrings(
    namespace: str,
) -> None:
    context = REQUIRED_VM_CONTEXT | {'vmNS': namespace}

    vm = yaml.safe_load(Render(context))

    assert (vm['metadata']['namespace'] == namespace)
    assert (isinstance(vm['metadata']['namespace'], str))


def test_Render_VMtemplate_SerializesNamespaceBreakoutAsData() -> None:
    namespace = 'safe"\n  annotations:\n    injected: true\n  #'
    context = REQUIRED_VM_CONTEXT | {'vmNS': namespace}

    vm = yaml.safe_load(Render(context))

    assert (vm['metadata']['namespace'] == namespace)
    assert (set(vm['metadata']) == {'name', 'namespace', 'labels'})


@pytest.mark.parametrize('value', [
    'quoted"value',
    r'C:\Synthetic\Path',
    'line one\nline two',
    'control\x01value',
])
def test_Render_VMtemplate_StringFieldsRoundTripExactlyOnce(
    value: str,
) -> None:
    context = REQUIRED_VM_CONTEXT | {
        'vmName': value,
        'vmNS': value,
        'vmDataVolumeName': value,
        'vmStorageSize': value,
        'vmStorageClass': value,
        'vmMemory': value,
    }

    vm = yaml.safe_load(Render(context))

    assert (vm['metadata'] == {
        'name': value,
        'namespace': value,
        'labels': {'usrMeta.vmGroup': value},
    })
    dataVolume = vm['spec']['dataVolumeTemplates'][0]
    assert (dataVolume['metadata']['name'] == value)
    assert (dataVolume['metadata']['labels']['usrMeta.volGroup'] == value)
    assert (dataVolume['spec']['storage']['resources']['requests'] == {
        'storage': value,
    })
    assert (dataVolume['spec']['storage']['storageClassName'] == value)
    template = vm['spec']['template']
    assert (template['metadata']['labels'] == {
        'kubevirt.io/domain': value,
        'kubevirt.io/vm': value,
    })
    domain = template['spec']['domain']
    assert (domain['memory']['guest'] == value)
    assert (domain['resources'] == {
        'limits': {'memory': value},
        'requests': {'memory': value},
    })
    assert (template['spec']['volumes'][0]['dataVolume']['name'] == value)
    for emitted in (
        vm['metadata']['namespace'], dataVolume['metadata']['name'],
        dataVolume['spec']['storage']['resources']['requests']['storage'],
        dataVolume['spec']['storage']['storageClassName'],
        domain['memory']['guest'],
        template['spec']['volumes'][0]['dataVolume']['name'],
    ):
        assert (type(emitted) is type(value))


@pytest.mark.parametrize('value', [123, 1.25, True, None])
def test_Render_VMtemplate_RejectsNonStringVMnameWithoutCoercion(
    value: object,
) -> None:
    with pytest.raises(TypeError):
        Render(REQUIRED_VM_CONTEXT | {'vmName': value})


@pytest.mark.parametrize('value', [123, 1.25, True, None])
def test_Render_VMtemplate_PreservesNativeScalarEmissions(
    value: object,
) -> None:
    fields = (
        'vmNS', 'vmDataVolumeName', 'vmStorageSize', 'vmStorageClass',
        'vmMemory',
    )
    context = REQUIRED_VM_CONTEXT | dict.fromkeys(fields, value)

    vm = yaml.safe_load(Render(context))
    dataVolume = vm['spec']['dataVolumeTemplates'][0]
    template = vm['spec']['template']
    domain = template['spec']['domain']

    assert (vm['metadata']['namespace'] == value)
    assert (type(vm['metadata']['namespace']) is type(value))
    assert (dataVolume['metadata']['name'] == value)
    assert (dataVolume['spec']['storage']['resources']['requests'] == {
        'storage': value,
    })
    assert (dataVolume['spec']['storage']['storageClassName'] == value)
    assert (domain['memory']['guest'] == value)
    assert (template['spec']['volumes'][0]['dataVolume']['name'] == value)


@pytest.mark.parametrize(
    ('missingKey', 'context'),
    [
        ('vmDataVolumeSource', {'sshPublicKeyB64': SSH_PUBLIC_KEY_B64}),
        ('sshPublicKeyB64', {'vmDataVolumeSource': VM_SOURCE}),
    ],
)
def test_Render_VMtemplate_ReportsMissingRequiredContext(
    missingKey: str,
    context: dict,
) -> None:
    vmName = mock.MagicMock()
    vmName.__str__.side_effect = AssertionError(
        'VM name coerced before checks',
    )
    context = context | {'vmName': vmName}

    with pytest.raises(UndefinedError, match=missingKey):
        Render(context)

    assert (missingKey not in context)
    vmName.__str__.assert_not_called()


@pytest.mark.parametrize(
    ('field', 'value'),
    [
        ('vmDataVolumeSource', {}),
        ('vmDataVolumeSource', []),
        ('vmDataVolumeSource', 's3'),
        ('vmDataVolumeSource', None),
        ('vmDataVolumeSource', True),
        ('vmDataVolumeSource', 123),
        ('vmDataVolumeSource', 1.5),
        ('sshPublicKeyB64', ''),
        ('sshPublicKeyB64', '  '),
        ('sshPublicKeyB64', 123),
        ('sshPublicKeyB64', None),
        ('sshPublicKeyB64', {}),
        ('sshPublicKeyB64', []),
        ('sshPublicKeyB64', True),
        ('sshPublicKeyB64', 1.5),
        ('vmCpuCores', 0),
        ('vmCpuCores', -1),
        ('vmCpuCores', True),
        ('vmCpuCores', 4.0),
        ('vmCpuCores', '4'),
        ('vmCpuCores', None),
        ('vmCpuCores', False),
        ('vmCpuCores', {}),
        ('vmCpuCores', []),
        ('vmCpuCores', ''),
    ],
)
def test_Render_VMtemplate_RejectsInvalidContractValues(
    field: str,
    value: object,
) -> None:
    vmName = mock.MagicMock()
    vmName.__str__.side_effect = AssertionError(
        'VM name coerced before checks',
    )
    context = REQUIRED_VM_CONTEXT | {field: value, 'vmName': vmName}

    with pytest.raises(UndefinedError, match=field):
        Render(context)

    vmName.__str__.assert_not_called()


def test_Render_VMtemplate_RejectsNonSerializableNameWithoutCoercion() -> None:
    vmName = mock.MagicMock()
    vmName.__str__.side_effect = AssertionError('VM name conversion reached')

    with pytest.raises(TypeError, match='not JSON serializable'):
        Render(REQUIRED_VM_CONTEXT | {'vmName': vmName})

    vmName.__str__.assert_not_called()


def test_Render_VMtemplate_PreservesStructuredSourceTypes() -> None:
    source = {
        'http': {
            'url': 'https://example.invalid/image?value="quoted"\nnext',
            'extraHeaders': ['X-False: false', 'X-Null: null'],
            'secretRef': None,
            'insecureTLS': False,
        },
    }
    context = REQUIRED_VM_CONTEXT | {'vmDataVolumeSource': source}

    vm = yaml.safe_load(Render(context))

    actual = vm['spec']['dataVolumeTemplates'][0]['spec']['source']
    assert (actual == source)
    assert (actual['http']['secretRef'] is None)
    assert (actual['http']['insecureTLS'] is False)
    assert (isinstance(actual['http']['extraHeaders'], list))


def test_Render_VMtemplate_FixesStructuralWikiIdentifiers() -> None:
    context = REQUIRED_VM_CONTEXT | {
        'vmRootDiskName': 'ignored-root',
        'vmCloudInitDiskName': 'ignored-cloud-init',
        'vmNetworkName': 'ignored-network',
        'vmInputName': 'ignored-input',
        'vmRunStrategy': 'Always',
        'vmArchitecture': 'arm64',
        'vmMachineType': 'ignored-machine',
    }

    vm = yaml.safe_load(Render(context))
    templateSpec = vm['spec']['template']['spec']
    devices = templateSpec['domain']['devices']

    assert (vm['spec']['runStrategy'] == 'Manual')
    assert (templateSpec['architecture'] == 'amd64')
    assert (devices['disks'][0] == {
        'bootOrder': 1,
        'disk': {'bus': 'virtio'},
        'name': 'vhd--00-fs-rootfs',
    })
    assert (devices['disks'][1] == {
        'cdrom': {'bus': 'sata'},
        'name': 'cloud-init-disk',
    })
    assert (devices['inputs'] == [
        {'bus': 'usb', 'name': 'tablet', 'type': 'tablet'},
    ])
    assert (devices['interfaces'] == [
        {'masquerade': {}, 'model': 'virtio', 'name': 'nic--0'},
    ])
    assert (templateSpec['networks'] == [{'name': 'nic--0', 'pod': {}}])
    assert (templateSpec['volumes'][0]['name'] == 'vhd--00-fs-rootfs')
    assert (templateSpec['volumes'][1]['name'] == 'cloud-init-disk')
