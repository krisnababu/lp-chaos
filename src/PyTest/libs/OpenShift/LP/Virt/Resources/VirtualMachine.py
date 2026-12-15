'''OpenShift Virtualization VirtualMachine resource handler.'''
from typing import Any, Optional
import json
import logging
import time

from libs.OpenShift.OCP.CLI.OC import OCcli
from libs.OpenShift.OCP.Resources import OwnInf, ResCfg, _ResCreate, _ValResCfg

logs = logging.getLogger(__name__)


def Create(
    oc: OCcli,
    resCfg: ResCfg,
    ownInf: Optional[OwnInf] = None,
    optsNewRes: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    '''
    Create or reuse a VirtualMachine from an authoritative YAML manifest.

    :param oc:          CLI client for the target OpenShift cluster.
    :param resCfg:
        Authorative mode input (see `ResCfg` for details):
            ResCfg(yaml=<authResManifest>)
    :param ownInf:      Optional ownership records for newly created VMs.
    :param optsNewRes:  Creation options, including wait condition and timeout.

    :return:            Existing or newly created resource live state.

    :raises ValueError: YAML is absent or has a different resource kind.
    :raises RuntimeError: Resource creation or resolution failed.
    '''
    if (resCfg.yaml is None):
        raise ValueError('VirtualMachine creation requires YAML.')
    _ValResCfg(resCfg, (set(), set()), (set(), set()), 'VirtualMachine')
    return _ResCreate(oc, resCfg.yaml, ownInf, optsNewRes=optsNewRes)

def getDV(
    oc: OCcli,
    vmName: str,
    ns: str
) -> str | None:
    '''
    Get the DataVolume name backing a VirtualMachine's root volume.

    Resolves the root disk as the one with `bootOrder: 1` in
    `spec.template.spec.domain.devices.disks`, then looks up the matching
    volume (by disk name) to read its DataVolume name. A VM with multiple
    disks/volumes (e.g. root plus data disks) is not assumed to list the
    root volume first.

    :param oc:      CLI client for the target OpenShift cluster.
    :param vmName:  VirtualMachine resource name.
    :param ns:      Namespace containing the VirtualMachine.

    :return:        DataVolume name, or `None` if the lookup fails.
    '''
    rootDisk = oc.Run(
        'get',
        'vm',
        vmName,
        o='jsonpath={.spec.template.spec.domain.devices.disks[?(@.bootOrder==1)].name}',
        n=ns
    )
    if not rootDisk.success or not rootDisk.stdout.strip():
        return None
    diskName = rootDisk.stdout.strip()
    dv = oc.Run(
        'get',
        'vm',
        vmName,
        o=(
            'jsonpath={.spec.template.spec.volumes[?(@.name=="'
            f'{diskName}'
            '")].dataVolume.name}'
        ),
        n=ns
    )
    if dv.success:
       return dv.stdout.strip()
    return None

def getPVC(
    oc: OCcli,
    dvName: str,
    ns: str
) -> str | None:
    '''
    Get the PersistentVolume name bound to a DataVolume's underlying PVC.

    :param oc:      CLI client for the target OpenShift cluster.
    :param dvName:  DataVolume name (shares its name with the backing PVC).
    :param ns:      Namespace containing the PVC.

    :return:        PersistentVolume name, or `None` if the lookup fails.
    '''
    pvc = oc.Run(
        'get',
        'pvc',
        dvName,
        o='jsonpath={.spec.volumeName}',
        n=ns
    )
    if pvc.success:
       return pvc.stdout.strip()
    return None

def getPVPoolImage(
    oc: OCcli,
    pvcName: str,
    ns: str
) -> list[str] | None:
    '''
    Get the Ceph/CSI pool and image name backing a PersistentVolume.

    :param oc:      CLI client for the target OpenShift cluster.
    :param pvcName: PersistentVolume name.
    :param ns:      Namespace (currently unused; lookup is cluster-scoped).

    :return:
        A `[pool, imageName]` list parsed from the PV's CSI volume
        attributes, or `None` if the lookup fails.
    '''
    poolImage = oc.Run(
        'get',
        'pv',
        pvcName,
        o='jsonpath={.spec.csi.volumeAttributes.pool},{.spec.csi.volumeAttributes.imageName}',
        n=ns
    )
    if poolImage.success:
       return poolImage.stdout.strip().split(',')
    return None

def getVMReadyStatus(
    oc: OCcli,
    vmName: str,
    ns: str
) -> bool | None:
    '''
    Get a VirtualMachine's `Ready` condition status as a real bool.

    Kubernetes conditions always carry `status` as the string `"True"`,
    `"False"`, or `"Unknown"` — this normalizes that into a Python bool
    (or `None` for `"Unknown"`/a missing condition/a failed lookup).

    :param oc:      CLI client for the target OpenShift cluster.
    :param vmName:  VirtualMachine resource name.
    :param ns:      Namespace containing the VirtualMachine.

    :return:        True/False for a known Ready status; `None` otherwise.
    '''
    vmStatus = oc.Run(
        'get',
        'vm',
        vmName,
        o='jsonpath={.status.conditions[?(@.type=="Ready")]}',
        n=ns
    )
    if not vmStatus.success:
       return None
    details = vmStatus.stdout.strip()
    if not details:
        return None
    rawStatus = json.loads(details).get('status')
    if rawStatus == 'True':
        return True
    if rawStatus == 'False':
        return False
    return None  # e.g. "Unknown", or condition missing entirely


def waitUntilRebooted(
    oc: OCcli,
    vmName: str,
    ns: str,
    attempts: int = 20,
    pollIntervalSec: int = 20,
) -> bool:
    '''
    Wait for a VM to go through a full not-ready/ready cycle.

    Polls the `Ready` condition, first waiting to see it go `False`, then
    waiting for it to go `True` again. This only proves the guest became
    reachable again (availability) — a WinRM/connectivity interruption can
    produce the same False->True cycle without an actual OS reboot. Callers
    needing to confirm a real reboot occurred must additionally compare the
    guest's boot timestamp (e.g. `WindowsGuestOps.GetBootTime()`) from
    before and after this call.

    :param oc:               CLI client for the target OpenShift cluster.
    :param vmName:           VirtualMachine resource name.
    :param ns:               Namespace containing the VirtualMachine.
    :param attempts:         Maximum number of polls.
    :param pollIntervalSec:  Seconds to wait between polls.

    :return:
        True if the full not-ready -> ready cycle was observed; False if
        it wasn't within `attempts`.
    '''
    rebootDetected = False
    for _ in range(attempts):
        status = getVMReadyStatus(oc=oc, vmName=vmName, ns=ns)
        if not rebootDetected:
            if status is False:
                logs.info('Reboot detected, status turned False: %s', status)
                rebootDetected = True
        elif status is True:
            logs.info('VM ready again after reboot, status turned True: %s', status)
            return True
        time.sleep(pollIntervalSec)
    return False