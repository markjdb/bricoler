#
# Copyright (c) Mark Johnston <markj@FreeBSD.org>
#
# SPDX-License-Identifier: BSD-2-Clause
#

import functools
import glob
import json
import os
import pydoc
import re
import shutil
import sqlite3
import subprocess
import sys
import textwrap
import time
import coloredlogs
import logging as log

from abc import abstractmethod
from datetime import datetime
from enum import Enum
from importlib import resources
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Type, Union

from .bench.metric import MetricRegistry
from .bench.workload import run_workloads

from .config import Config
from .git import GitRepository
from .mtree import MtreeFile
from .task import Task, TaskParameter, TaskParameterBinding, TaskMeta, TaskSchedule
from .util import EmailReport, P9ShareList, chdir, host_machine, info, install_missing_packages, run_cmd, warn, ncpu
from .vm import FreeBSDVM, VMImage, VMHypervisor, BhyveRun, QEMURun, RVVMRun, SSHCommandRunner, VMRun


class KyuaDB:
    SCHEMA_VERSION = 3

    class Result(Enum):
        PASSED = 'passed'
        FAILED = 'failed'
        SKIPPED = 'skipped'
        BROKEN = 'broken'

    def __init__(self, path: Path):
        self.path = path
        self.conn = sqlite3.connect(path)

        res = self.conn.execute("SELECT schema_version from metadata").fetchone()
        if res is None:
            raise ValueError(f"KyuaDB: No schema_version found in {path}")
        if res[0] != self.SCHEMA_VERSION:
            raise ValueError(f"KyuaDB: Unsupported schema_version {res[0]} in {path}")

    @functools.cache
    def _results(self, restype: Result) -> List[str]:
        cursor = self.conn.cursor()
        cursor.execute(f"""
            SELECT tp.relative_path, tc.name
            FROM test_results tr
            JOIN test_cases tc ON tr.test_case_id = tc.test_case_id
            JOIN test_programs tp ON tc.test_program_id = tp.test_program_id
            WHERE tr.result_type = '{restype.value}'
        """)
        results = cursor.fetchall()
        return [f"{row[0]}:{row[1]}" for row in results]

    def passed(self) -> List[str]:
        return self._results(self.Result.PASSED)

    def failed(self) -> List[str]:
        return self._results(self.Result.FAILED)

    def skipped(self) -> List[str]:
        return self._results(self.Result.SKIPPED)

    def broken(self) -> List[str]:
        return self._results(self.Result.BROKEN)

    @functools.cache
    def all_tests(self) -> List[str]:
        cursor = self.conn.cursor()
        cursor.execute("""
            SELECT tp.relative_path, tc.name
            FROM test_cases tc
            JOIN test_programs tp ON tc.test_program_id = tp.test_program_id
        """)
        return [f"{row[0]}:{row[1]}" for row in cursor.fetchall()]


class FreeBSDSrcRepository(GitRepository):
    @functools.cache
    def get___FreeBSD_version(self) -> int:
        file = self.path / 'sys' / 'sys' / 'param.h'
        with file.open('r') as f:
            pattern = re.compile(r'^\s*#define\s+__FreeBSD_version\s+(\d+)')
            for line in f:
                match = pattern.match(line)
                if match:
                    return int(match.group(1))
            raise ValueError(
                f"Could not obtain __FreeBSD_version from {file}"
            )

    def make(self, args: List[str], **kwargs):
        cmd = ['make', '-C', self.path.resolve()] + args
        # Don't skip the command if we need to capture output.
        skip = self._no_cmds and not kwargs.get('capture_output', False)
        return run_cmd(cmd, skip=skip, **kwargs)

    @functools.cache
    def machine_targets(self) -> List[str]:
        pattern = re.compile(r'^\s*\w+/\w+$')
        output = self.make(['targets'], capture_output=True).stdout.decode()
        targets = []
        for line in output.splitlines():
            if pattern.match(line.strip()):
                targets.append(line.strip())
        return targets


class GitCheckoutTask(Task):
    """
    Clone a git repository, or update an existing clone.

    Alternately, pass a filesystem path for the "url" parameter instead
    of a URL or ssh address to use an existing local clone.
    """
    name = "git-checkout"

    parameters = {
        'branch': TaskParameter(
            description="Branch to check out",
        ),
        'shallow': TaskParameter(
            description="Perform a shallow clone and fetch",
            default=True,
        ),
        'url': TaskParameter(
            description="URL of the Git repository to clone, or a filesystem path",
            required=True,
        ),
    }
    outputs = {
        'repo': GitRepository
    }

    def run(self, ctx, repotype: Type[GitRepository] = GitRepository):
        repo = repotype(self.url, Path("./src"), self.branch,
                        shallow=self.shallow, no_cmds=self.skip)
        repo.update(shallow=self.shallow)
        return {'repo': repo}


class FreeBSDSrcGitCheckoutTask(GitCheckoutTask):
    """
    Clone the FreeBSD src tree, or update an existing clone.
    """
    name = "freebsd-src-git-checkout"

    url = "anongit@git.freebsd.org:src.git"
    branch = "main"

    outputs = {
        'repo': FreeBSDSrcRepository,
        'FreeBSD_version': int,
    }

    def run(self, ctx):
        outputs = super().run(ctx, repotype=FreeBSDSrcRepository)
        outputs['FreeBSD_version'] = outputs['repo'].get___FreeBSD_version()
        return outputs


class FreeBSDSrcBuildTask(Task):
    """
    Build a FreeBSD source tree.  On its own this does nothing, the invoker
    needs to specify some build targets.
    """
    name = "freebsd-src-build"

    parameters = {
        'clean': TaskParameter(
            description="Clean build directories before building",
            default=False,
        ),
        'kernel_config': TaskParameter(
            description="Kernel configuration to build",
            default="GENERIC",
        ),
        'kernel_only': TaskParameter(
            description="Only build kernel targets",
            default=False
        ),
        'machine': TaskParameter(
            description="Target machine architecture",
            default=host_machine(),
        ),
        'make_options': TaskParameter(
            description="Additional make(1) options to pass to the build",
            type=str,  # XXX-MJ List[str]
        ),
        'make_targets': TaskParameter(
            description="Make targets to build",
            type=str,  # XXX-MJ List[str]
            default=''
        ),
        'objdir': TaskParameter(
            description="Object directory path for the build",
            type=Path,  # XXX-MJ default must be computed after some partial eval
        ),
        'toolchain': TaskParameter(
            description="Toolchain to use for the build",
        ),
    }

    inputs = {
        'src': FreeBSDSrcGitCheckoutTask,
    }

    outputs = {
        'machine': str,
        'metalog': MtreeFile,
        'objdir': Path,
        'repo': FreeBSDSrcRepository,
        'stagedir': Path,
    }

    def run(self, ctx):
        # See if the user specified a valid target platform.
        if '/' not in self.machine:
            machine = self.machine
            machine_arch = ''
        else:
            (machine, machine_arch) = self.machine.split('/', maxsplit=1)
        targets = self.src.repo.machine_targets()
        if machine_arch == '':
            matches = [target for target in targets if target.startswith(f"{machine}/")]
            if len(matches) == 1:
                machine_arch = matches[0].split('/', maxsplit=1)[1]
            else:
                raise ValueError(
                    f"Multiple architectures found for machine '{machine}': {' '.join(matches)}'"
                )
        if f"{machine}/{machine_arch}" not in targets:
            raise ValueError(
                f"Unknown target platform: {self.machine}"
            )

        # If the kernel config is a path, extract the basename and dirname.
        kernconf = self.kernel_config
        kernconfdir = None
        if '/' in kernconf:
            kernconf = Path(kernconf).name
            kernconfdir = Path(self.kernel_config).parent

        objdir = self.objdir
        if objdir is None:
            objdir = Path(f"./obj.{machine}.{machine_arch}").resolve()
        objdir.mkdir(parents=True, exist_ok=True)

        stagedir = Path(f"./stage.{machine}.{machine_arch}").resolve()
        stagedir.mkdir(parents=True, exist_ok=True)

        mtree = MtreeFile()
        for target in self.make_targets.split():
            metalog = stagedir / f"METALOG.{target}.mtree"

            skip = self.skip or (self.kernel_only and target not in ["buildkernel", "installkernel"])
            if not skip:
                with open(metalog, 'w') as f:
                    f.truncate(0)

            args = [
                target,
                "-ss",
                "-de",
                "-j", ctx.max_jobs,
                "-DNO_ROOT",
                f"DESTDIR={stagedir}",
                f"METALOG={metalog}",
                f"TARGET={machine}",
                f"TARGET_ARCH={machine_arch}",
                f"KERNCONF={kernconf}",
                "WITH_REPRODUCIBLE_BUILD=yes",
                "WITH_CCACHE_BUILD=yes",
            ]
            if kernconfdir is not None:
                args.append(f"KERNCONFDIR={kernconfdir}")
            if self.clean:
                args.append("WITH_CLEAN=")
            else:
                args.append("WITHOUT_CLEAN=")
            if self.toolchain is not None:
                args.append(f"CROSS_TOOLCHAIN={self.toolchain}")
            if self.make_options is not None:
                args += self.make_options.split()

            env = {
                "MAKEOBJDIRPREFIX": objdir,
                "SRCCONF": "/dev/null",
                "__MAKE_CONF": "/dev/null",
                "SRC_ENV_CONF": "/dev/null",
            }

            if not skip:
                self.src.repo.make(args, env=env)

            mtree.load(metalog, append=True, contents_root=stagedir)

        return {
            'machine': f"{machine}/{machine_arch}",
            'metalog': mtree,
            'objdir': objdir / self.src.repo.path.relative_to("/") / f"{machine}.{machine_arch}",
            'repo': self.src.repo,
            'stagedir': stagedir,
        }


class FreeBSDSrcBuildAndInstallTask(FreeBSDSrcBuildTask):
    make_targets = "buildworld buildkernel installworld installkernel distribution"


class FreeBSDPkgBaseBuildTask(FreeBSDSrcBuildTask):
    make_targets = "buildworld buildkernel packages"


class FreeBSDVMImageFilesystem(Enum):
    UFS = 'ufs'
    ZFS = 'zfs'


class FreeBSDVMImageTask(Task):
    """
    Build a FreeBSD VM image, optionally adding an overlay tree, installing
    packages, and applying other customizations.
    """
    name = "freebsd-vm-image"

    inputs = {
        'src': FreeBSDSrcGitCheckoutTask,
        'build': FreeBSDSrcBuildAndInstallTask,
    }

    outputs = {
        'image': VMImage,
        'objdir': Path,
        'ssh_key': Path,
        'sysroot': Path,
    }

    parameters = {
        'filesystem': TaskParameter(
            description="Filesystem type for the VM image",
            type=FreeBSDVMImageFilesystem,  # XXX-MJ validate enum
            default=FreeBSDVMImageFilesystem.UFS,
        ),
        'fstab_entries': TaskParameter(
            description="Additional fstab entries to add to the image",
            type=str,  # XXX-MJ List[str]
            default=''
        ),
        'hostname': TaskParameter(
            description="Hostname for the VM",
            default='freebsd',
        ),
        'image_size': TaskParameter(
            description="Size of the filesystem image in GiB",
            default=10,
        ),
        'loader_tunables': TaskParameter(
            description="Loader tunables for the VM",
            type=str,  # XXX-MJ Dict[str, str]
            default='',
        ),
        'overlay': TaskParameter(
            description="Path to an overlay directory to copy into the image",
            type=Path,
        ),
        'packages': TaskParameter(
            description="A list of packages to install into the image",
        ),
        'package_repo_file': TaskParameter(
            description="Path to a pkg(8) repository configuration file used to fetch packages",
            type=Path,
            # XXX-MJ should be a default
        ),
        'rc_kld_list': TaskParameter(
            description="A list of kernel modules to load at boot time",
        ),
        'rc_services_list': TaskParameter(
            description="A list of rc services to enable at boot time",
        ),
        'single_user': TaskParameter(
            description="Boot into single-user mode",
            default=False,
        ),
        'sudo_users': TaskParameter(
            description="A list of users to grant sudo privileges, useful for tests",
            type=str,
        ),
        'swap_size': TaskParameter(
            description="Size of the swap partition",
            default="2G",
        ),
        'sysctls': TaskParameter(
            description="A list of sysctl(8) settings to apply to the image",
            type=str,  # XXX-MJ Dict[str, str]
        ),
    }

    def run(self, ctx):
        machine = self.build.machine
        metalog: MtreeFile = self.build.metalog
        stagedir = self.build.stagedir
        zfs_pool_name = "zroot"

        outputs = {}

        # Create ssh keys for the VM.
        with chdir(Path("./ssh-keys")):
            keyfile = Path.cwd() / "id_ed25519_root"
            if not keyfile.is_file():
                self.run_cmd(["ssh-keygen", "-t", "ed25519", "-f", str(keyfile), "-N", ""])
            metalog.add_file(keyfile.with_suffix('.pub'),
                             Path("root/.ssh/authorized_keys"))
            outputs['ssh_key'] = keyfile

        def add_config_file(
            _path: Union[Path, str],
            *args,
            source: Optional[Path] = None,
            comment_delimiter: str = "#",
        ) -> None:
            if self.skip:
                return
            path = Path(_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            if source is not None:
                shutil.copyfile(source, path)
                mode = "a"
            else:
                mode = "w"
            with path.open(mode) as f:
                f.write(f"{comment_delimiter} Added by bricoler\n")
                contents = [textwrap.dedent(arg).strip() for arg in args if arg != ""]
                f.write(str.join("\n", contents) + "\n")
            metalog.add_file(path.resolve(), path)

        if self.overlay is not None:
            metalog.add_overlay(self.overlay)

        add_config_file("etc/ssh/sshd_config",
                        "PermitRootLogin without-password",
                        source=(stagedir / "etc/ssh/sshd_config"))

        kld_list = self.rc_kld_list.split() if self.rc_kld_list else []
        service_list = self.rc_services_list.split() if self.rc_services_list else []
        add_config_file("etc/rc.conf",
                        f"hostname={self.hostname}",
                        "ifconfig_vtnet0=SYNCDHCP",
                        "ifconfig_em0=SYNCDHCP",
                        "defaultroute_delay=2",
                        "sshd_enable=YES",
                        "sshd_rsa_enable=NO",
                        *[f"kld_list=\"${{kld_list}} {kld}\"" for kld in kld_list],
                        *[f"{service}_enable=YES" for service in service_list],
                        f"""
                        zfs_enable=YES
                        zpool_reguid={zfs_pool_name}
                        zpool_upgrade={zfs_pool_name}
                        """ if self.filesystem == FreeBSDVMImageFilesystem.ZFS else "")

        fstab_entries = [e for e in self.fstab_entries.split('\n') if e.strip()]
        for entry in fstab_entries:
            entry_components = entry.split(' ')
            if len(entry_components) < 2:
                raise ValueError(f"invalid fstab entry: {entry}")
            mountpoint = entry_components[1]
            mountpoint = mountpoint.lstrip('/')
            metalog.add_dir(Path(mountpoint))

        add_config_file("etc/fstab",
                        """
                        /dev/gpt/rootfs / ufs rw 1 1
                        """ if self.filesystem == FreeBSDVMImageFilesystem.UFS else "",
                        """
                        none /dev/fd fdescfs rw 0 0
                        /dev/gpt/swap non swap sw 0 0
                        """,
                        *[entry for entry in fstab_entries])

        add_config_file("boot/loader.conf",
                        "autoboot_delay=1",
                        "beastie_disable=YES",
                        "loader_logo=none",
                        "console=comconsole",
                        "kernel_options=-s" if self.single_user else "",
                        "kern.geom.label.disk_ident.enable=0",
                        "p9fs_load=YES",
                        "virtio_p9fs_load=YES",
                        "zfs_load=YES" if self.filesystem == FreeBSDVMImageFilesystem.ZFS else "",
                        *[tunable for tunable in self.loader_tunables.split()])

        if self.sysctls is not None:
            add_config_file("etc/sysctl.conf",
                            *[sysctl for sysctl in self.sysctls.split()],
                            source=(stagedir / "etc/sysctl.conf"))

        if self.sudo_users is not None:
            for user in self.sudo_users.split():
                add_config_file(f"usr/local/etc/sudoers.d/{user}",
                                f"{user} ALL=(ALL) NOPASSWD: ALL")

        add_config_file("firstboot")

        if self.packages is not None and len(self.packages) > 0:
            major = self.src.FreeBSD_version // 100000
            pkgabi = f"FreeBSD:{major}:{machine.split('/')[1]}"

            pkg_root = Path.cwd() / "pkg" / pkgabi
            cache_dir = pkg_root / "cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            db_dir = pkg_root / "db"
            db_dir.mkdir(parents=True, exist_ok=True)
            repos_dir = pkg_root / "repo"
            repos_dir.mkdir(parents=True, exist_ok=True)

            # Set up a pkg repository configuration.
            if self.package_repo_file is None:
                with resources.as_file(resources.files("bricoler") / "pkg.conf") as src:
                    shutil.copyfile(src, repos_dir / "pkg.conf")
            else:
                shutil.copyfile(self.package_repo_file, repos_dir / "pkg.conf")

            def pkg_cmd(*args, **kwargs):
                cmd = [
                    "pkg",
                    "-o", "ASSUME_ALWAYS_YES=true",
                    "-o", "INSTALL_AS_USER=yes",
                    "-o", f"ABI={pkgabi}",
                    "-o", f"PKG_CACHEDIR={cache_dir}",
                    "-o", f"PKG_DBDIR={db_dir}",
                    "-o", f"OSVERSION={self.src.FreeBSD_version}",
                    "-o", f"REPOS_DIR={repos_dir}",
                ]
                cmd += list(args)
                return self.run_cmd(cmd, **kwargs)

            stage_dir = pkg_root / "stage"
            pkg_reldir = "root/pkg"
            pkg_dir = stage_dir / pkg_reldir
            pkg_dir.mkdir(parents=True, exist_ok=True)
            pkg_cmd("update")
            pkg_cmd("fetch", "--dependencies", "-o", pkg_dir, "pkg", *self.packages.split())
            pkg_cmd("-o", f"PKG_CACHEDIR={pkg_dir}", "clean")
            pkg_cmd("repo", pkg_dir)

            pkg_version = pkg_cmd("rquery", "%v", "pkg", capture_output=True).stdout
            pkg_version = pkg_version.decode().strip()
            pkg_pkg = "pkg-" + pkg_version + ".pkg"

            # We might have fetched a hashed package.  Make a symlink so the script
            # can find it during boot.  pkg-fetch sports a --symlink option that's
            # supposed to do it, but it creates broken symlinks at the moment. See
            # https://github.com/freebsd/pkg/pull/2587
            if not Path(pkg_dir / "All" / pkg_pkg).is_file():
                matches = glob.glob(str(pkg_dir / "All/Hashed" / f"pkg-{pkg_version}*.pkg"))
                if len(matches) > 0:
                    (pkg_dir / "All" / pkg_pkg).symlink_to(Path("Hashed") / Path(matches[0]).name)
                else:
                    raise ValueError(f"Could not find fetched {pkg_pkg} in {pkg_dir / 'All'}")

            metalog.add_overlay(stage_dir)

            add_config_file("etc/pkg/local.conf",
                            f"""
                            local: {{
                                url: "file:///{pkg_reldir}",
                                signature_type: "none",
                            }}
                            """)

            add_config_file("etc/rc.local",
                            f"""
                            bricoler_add_pkg()
                            {{
                                IGNORE_OSVERSION=yes pkg install -y -r local $1
                            }}

                            bricoler_add_pkgs()
                            {{
                                export PATH=${{PATH}}:/usr/local/sbin:/usr/local/bin
                                echo ""
                                echo "bricoler: Running first-boot setup"
                                # Older version of pkg(7) don't use basename().
                                cd /{pkg_reldir}/All
                                # Install pkg(8).
                                IGNORE_OSVERSION=yes pkg add -r local {pkg_pkg}
                                # Install the requested packages one at a time,
                                # so that an installation failure (most likely
                                # due to some package not being available) doesn't
                                # prevent the rest of the packages from being
                                # installed.
                                for pkg in {self.packages}; do
                                    bricoler_add_pkg $pkg
                                done
                            }}

                            if [ -f /firstboot ]; then
                                bricoler_add_pkgs
                            fi
                            """)

        metalog_path = Path.cwd() / "METALOG.mtree"
        metalog.write(metalog_path)

        image_prefix = f"image.{self.build.machine.replace('/', '.')}"
        esp_image_path = Path.cwd() / f"{image_prefix}-esp.fs"
        fs_image_path = Path.cwd() / f"{image_prefix}.{self.filesystem.value}"
        vm_image_path = Path.cwd() / f"{image_prefix}.img"

        makefs_cmd = ["makefs"]
        if self.filesystem == FreeBSDVMImageFilesystem.UFS:
            makefs_cmd += [
                "-t", "ffs",
                "-Z",
                "-o", "softupdates=1",
                "-o" "version=2"
            ]
        else:
            makefs_cmd += [
                "-t", "zfs",
                "-o", f"poolname={zfs_pool_name}",
                "-o", f"bootfs={zfs_pool_name}"
            ]
        makefs_cmd += [
            "-DD",
            "-s", f"{self.image_size}g",
            fs_image_path,
            metalog_path,
        ]

        with chdir(stagedir):
            self.run_cmd(makefs_cmd)

        has_efi = not (machine.startswith('i386/') or machine.startswith('powerpc/'))
        if has_efi:
            efi_loaders = {
                'amd64': "bootx64.efi",
                'arm': "bootarm.efi",
                'arm64': "bootaa64.efi",
                'riscv': "bootriscv64.efi",
            }
            esp_dir = Path(image_prefix + "-efi")
            shutil.rmtree(esp_dir, ignore_errors=True)
            with chdir(esp_dir / "EFI/BOOT"):
                efi_loader = efi_loaders[machine.split('/')[0]]
                shutil.copyfile(stagedir / "boot/loader.efi", Path(efi_loader))

            makefs_cmd = [
                "makefs",
                "-t", "msdos",
                "-o", "fat_type=16",
                "-o", "sectors_per_cluster=1",
                "-o", "volume_label=EFI",
                "-s", "4m",
                esp_image_path,
                esp_dir,
            ]
            self.run_cmd(makefs_cmd)

        bootdir = stagedir / "boot"
        mkimg_cmd = [
            "mkimg",
            "-f", "raw",
            "-S", 512,
            "-o", vm_image_path,
        ]
        if machine.startswith('powerpc/'):
            mkimg_cmd += [
                "-s", "mbr",
                "-a", "1",
                "-p", f"prepboot:={bootdir / 'boot1.elf'}"
                "-p", f"freebsd:={vm_image_path}",
            ]
        else:
            mkimg_cmd += ["-s", "gpt"]
            if machine.startswith('amd64/') or machine.startswith('i386/'):
                mkimg_cmd += [
                    "-b", f"{bootdir / 'pmbr'}",
                    "-p", f"freebsd-boot/bootfs:={bootdir / 'gptboot'}",
                ]
            if has_efi:
                mkimg_cmd += [
                    "-p", f"efi:={esp_image_path}",
                ]
            mkimg_cmd += [
                "-p", f"freebsd-swap/swap::{self.swap_size}",
                "-p", f"freebsd-{self.filesystem.value}/rootfs:={fs_image_path}",
            ]

        self.run_cmd(mkimg_cmd)

        outputs['image'] = VMImage(vm_image_path, machine, self.filesystem.value)
        outputs['objdir'] = self.build.objdir
        outputs['sysroot'] = stagedir

        return outputs


class FreeBSDVMBootTask(Task):
    """
    Boot a FreeBSD VM image using QEMU or bhyve.

    In interactive mode, the VM console is provided on standard stdin/stdout,
    and this task does not return until the VM exits.  In non-interactive mode,
    bricoler owns the console and can interact with it
    """
    name = "freebsd-vm-boot"

    inputs = {
        'vm_image': FreeBSDVMImageTask,
    }

    parameters = {
        'block_driver': TaskParameter(
            description="Block driver to use for the VM's disks",
            default=VMRun.BlockDriver.VIRTIO,
            type=VMRun.BlockDriver
        ),
        'disk_list': TaskParameter(
            description="A list of extra files to add as disks",
            type=str
        ),
        'hypervisor': TaskParameter(
            description="Hypervisor to use for running the VM",
            type=VMHypervisor,
            # XXX-MJ should somehow default to qemu for non-native images
            default=lambda: VMHypervisor.BHYVE if BhyveRun.canrun() else VMHypervisor.QEMU,
        ),
        'interactive': TaskParameter(
            description="Run the VM in interactive mode",
            default=True,
        ),
        'memory': TaskParameter(
            description="Amount of memory to allocate to the VM in MiB",
            default=2048,
        ),
        'ncpus': TaskParameter(
            description="Number of CPUs to allocate to the VM",
            default=2,
        ),
        'nic_driver': TaskParameter(
            description="Network interface driver to use for the VM",
            default=VMRun.NetworkDriver.VIRTIO,
            type=VMRun.NetworkDriver
        ),
        'p9_shares': TaskParameter(
            description="Comma-separated list of shares of the form <share>:<path>",
            default=P9ShareList(),
            type=P9ShareList,
        ),
        'reboot': TaskParameter(
            description="Restart the VM when it exits due to a reboot",
            default=False,
        ),
    }

    outputs = {
        'vm': Optional[FreeBSDVM],
    }

    def run(self, ctx):
        match self.hypervisor:
            case VMHypervisor.BHYVE: cls = BhyveRun
            case VMHypervisor.QEMU: cls = QEMURun
            case VMHypervisor.RVVM: cls = RVVMRun
        vmrun = cls(
            image=self.vm_image.image,
            extra_disks=self.disk_list.split() if self.disk_list else [],
            memory=self.memory,
            ncpus=self.ncpus,
            block_driver=self.block_driver,
            nic_driver=self.nic_driver,
            p9_shares=self.p9_shares,
            ssh_key=self.vm_image.ssh_key,
        )

        # Save ssh and gdb addresses for later use.
        with open(Path.cwd() / "gdb-addr", "w") as f:
            f.write(f"{vmrun.gdb_addr[0]}:{vmrun.gdb_addr[1]}")
        with open(Path.cwd() / "ssh-addr", "w") as f:
            f.write(f"{vmrun.ssh_addr[0]}:{vmrun.ssh_addr[1]}")
        with open(Path.cwd() / "vnc-addr", "w") as f:
            f.write(f"{vmrun.vnc_addr[0]}:{vmrun.vnc_addr[1]}")
        # Symlink the ssh key as well.
        ssh_key_dest = Path.cwd() / "ssh_key"
        ssh_key_dest.unlink(missing_ok=True)
        ssh_key_dest.symlink_to(self.vm_image.ssh_key)
        # Symlink the staging directory so that we can easily find kernel symbols.
        sysroot = Path.cwd() / "sysroot"
        sysroot.unlink(missing_ok=True)
        sysroot.symlink_to(self.vm_image.sysroot)

        if self.interactive:
            self.run_cmd(vmrun.setup())
            vm = None
        else:
            console_log = open("vm-console.log", "wb")
            vm = FreeBSDVM(vmrun, logfiles=[console_log, sys.stdout.buffer])

        return {'vm': vm}

    def _gdb_cmd(self, search_path=None):
        if shutil.which("gdb") is None:
            raise ValueError("gdb is not available")
        sysroot = Path(os.readlink(Path.cwd() / "sysroot"))
        with open(Path.cwd() / "gdb-addr", "r") as f:
            addr = f.read().strip()
        (host, portstr) = addr.split(':', maxsplit=1)
        port = int(portstr)
        return [
            "gdb",
            "-ex", f"set sysroot {Path.cwd() / sysroot}",
            *["-ex", f"set solib-search-path {search_path}" if search_path is not None else []],
            "-ex", f"file {sysroot / 'boot/kernel/kernel'}",
            "-ex", f"source {sysroot / 'usr/lib/debug/boot/kernel/kernel-gdb.py'}",
            "-ex", f"target remote {host}:{port}",
        ]

    def _gdb(self, *args, search_path=None, **kwargs):
        gdb_cmd = self._gdb_cmd(search_path=search_path)
        self.run_cmd(gdb_cmd + list(args), process_group=0)

    def _gdb_backtrace(self, cpuid, search_path=None):
        """
        Run gdb in batch mode to get a backtrace with line numbers from
        the panicking thread.
        """
        logfile = Path.cwd() / "gdb-backtrace.txt"
        gdb_cmd = self._gdb_cmd(search_path=search_path)
        gdb_cmd += [
            "-ex", f"thread {cpuid + 1}",
            "-ex", f"set logging file {logfile}",
            "-ex", "set logging overwrite on",
            "-ex", "set logging enabled on",
            "-ex", "backtrace",
            "-ex", "set logging enabled off",
            "-ex", "quit",
            "-batch",
        ]
        try:
            run_cmd(gdb_cmd, capture_output=True)
            return logfile.read_text(errors='replace').rstrip()
        except Exception as e:
            warn(f"Failed to get gdb backtrace: {e}")
            return None

    def _ssh(self, *args):
        with open(Path.cwd() / "ssh-addr", "r") as f:
            addr = f.read().strip()
        (host, portstr) = addr.split(':', maxsplit=1)
        ssh = SSHCommandRunner((host, portstr), Path.cwd() / "ssh_key")
        ssh.run_cmd(list(args))

    def _vnc_addr(self, *args):
        with open(Path.cwd() / "vnc-addr", "r") as f:
            print(f.read().strip())

    actions = {
        'gdb': _gdb,
        'ssh': _ssh,
        'vnc-addr': _vnc_addr,
    }


class FreeBSDRegressionTestSuiteBuildTask(FreeBSDSrcBuildAndInstallTask):
    make_options = " ".join([
        # Remove some optional components to speed up the build.
        "WITHOUT_CLANG=", "WITHOUT_LLD=", "WITHOUT_LLDB=", "WITHOUT_LIB32=",
        # The in-tree ZFS tests take a long time to run and aren't very useful
        # outside of ZFS development.
        "WITHOUT_ZFS_TESTS=",
    ])


class FreeBSDRegressionTestSuiteVMImageTask(FreeBSDVMImageTask):
    image_size = 30

    loader_tunables = " ".join([
        "net.inet.ip.fw.default_to_accept=1",
        "net.inet.ipf.jail_allowed=1",
        "net.fibs=8",
        "vfs.usermount=1",
    ])

    packages = " ".join([
        "coreutils",
        "e2fsprogs-core",
        "filesystems/ext2",
        "fusefs-ext2",
        "gdb",
        "git-lite",
        "gtar",
        "isc-dhcp44-server",
        "jq",
        "ksh93",
        "linux_base-rl9",
        "llvm",
        "ndisc6",
        "net/py-dpkt",
        "net/tcptestsuite",
        "nist-kat",
        "nmap",
        "openvpn",
        "perl5",
        "pimd",
        "pjdfstest",
        "porch",
        "python",
        "python3",
        "devel/py-pytest",
        "devel/py-twisted",
        "net/scapy",
        "security/setaudit",
        "sg3_utils",
        "sudo",
    ])

    rc_kld_list = " ".join([
        "accf_data", "accf_dns", "accf_http", "accf_tls",
        "blake2",
        "carp",
        "cfiscsi",
        "cryptodev",
        "ctl",
        "dtraceall",
        "dummymbuf",
        "dummynet",
        "fusefs",
        "hwpmc",
        "if_bridge", "if_enc", "if_epair", "if_geneve", "if_gre", "if_lagg", "if_ovpn", "if_stf", "if_wg",
        "ipdivert",
        "ipfw", "ipfw_nat", "ipfw_nptv6",
        "ip_mroute", "ip6_mroute",
        "ipl",
        "ipsec",
        "mac_bsdextended", "mac_do", "mac_ipacl", "mac_portacl", "mqueuefs",
        "pf", "pflog", "pflow", "pfsync",
        "sctp",
        "snd_dummy",
        "tarfs",
        "tcpmd5",
        "unionfs",
        "zfs",
    ])

    rc_services_list = " ".join([
        "linux",
    ])

    sysctls = " ".join([
        "kern.ipc.tls.enable=1",
        "vfs.aio.enable_unsafe=1",
        "kern.crypto.allow_soft=1",
        "vm.panic_on_oom=1",
        "security.mac.bsdextended.enabled=0",
        "security.mac.ipacl.ipv4=0",
        "security.mac.ipacl.ipv6=0",
        "security.mac.portacl.enabled=0",
    ])

    inputs = {
        'build': FreeBSDRegressionTestSuiteBuildTask,
    }

    def run(self, ctx):
        metalog = self.build.metalog
        with resources.as_file(resources.files("bricoler") / "run-kyua") as src:
            metalog.add_file(src, Path("usr/tests/run-kyua"), mode=0o755)
        metalog.add_symlink(symlink_dest='/usr/local/bin/clang', path_in_image='usr/bin/cc')
        metalog.add_symlink(symlink_dest='/usr/local/bin/ld.lld', path_in_image='usr/bin/ld')
        metalog.add_symlink(symlink_dest='/usr/local/bin/clang-cpp', path_in_image='usr/bin/cpp')
        metalog.add_symlink(symlink_dest='/usr/local/bin/clang++', path_in_image='usr/bin/c++')
        return super().run(ctx)


class FreeBSDRegressionTestSuiteTask(FreeBSDVMBootTask):
    """
    Boot a virtual machine and run the FreeBSD regression test suite.
    """
    name = "freebsd-regression-test-suite"

    # XXX-MJ kernel_config should be GENERIC-DEBUG on stable branches
    interactive = False
    ncpus = os.cpu_count() // 2
    memory = 1024 * (os.cpu_count() // 2)

    inputs = {
        'vm_image': FreeBSDRegressionTestSuiteVMImageTask,
    }

    parameters = {
        'count': TaskParameter(
            description="Number of times to run the tests",
            default=1,
        ),
        'parallelism': TaskParameter(
            description="Number of tests to run in parallel",
            default=os.cpu_count() // 2,  # XXX-MJ duplicating the ncpus value
        ),
        'pause': TaskParameter(
            description="Pause after the test suite finishes instead of powering off the VM",
            default=False,
        ),
        'tests': TaskParameter(
            description="A space-separated list of test cases or test suites to run, "
                        "or the empty string to run all tests",
            default="",
        ),
        'gdb_on_panic': TaskParameter(
            description="Attach gdb when the VM panics",
            type=bool,
            default=lambda: sys.stdin.isatty(),
        ),
    }

    outputs = {
        'lingering_jails': str,
        'report_db_path': Path,
        'report_txt_path': Path,
        'uname_a': str,
    }

    def run(self, ctx):
        outputs = super().run(ctx)
        vm: FreeBSDVM = outputs['vm']
        if vm is None:
            raise ValueError(
                "Cannot run tests, VM must be run in non-interactive mode"
            )

        try:
            vm.boot_to_login()

            ssh = SSHCommandRunner(vm.vmrun.ssh_addr, vm.vmrun.ssh_key)

            profile_path = Path.cwd() / "kyua.profile"
            if profile_path.exists():
                ssh.scp_to(profile_path,
                           Path("/root/.kyua/profiles/kyua_usr_tests.profile"))

            cmd = [
                "/usr/tests/run-kyua",
                "-c", str(self.count),
                "-j", str(self.parallelism),
                "-r", "/root/kyua.db",
                "-o", "/root/kyua-report.txt",
            ] + self.tests.split()
            vm.sendcmd(cmd)
            vm.wait_for_prompt(timeout=10*3600)

            report_db_path = Path.cwd() / "kyua.db"
            report_txt_path = Path.cwd() / "kyua-report.txt"

            ssh.scp_from("/root/kyua.db", report_db_path)
            ssh.scp_from("/root/kyua-report.txt", report_txt_path)
            try:
                ssh.scp_from("/root/.kyua/profiles/kyua_usr_tests.profile",
                             profile_path)
            except subprocess.CalledProcessError:
                # Might be running a version of kyua that doesn't emit profiles.
                warn("Failed to retrieve kyua profile from VM")

            lingering_jails = ssh.get_output(["jls", "-v", "-d", "name"])
            uname_a = ssh.get_output(["uname", "-a"])

            if self.pause:
                info("Pausing after test run, leaving VM running")
                while True:
                    time.sleep(60)

            # We don't really need to power off the VM, but:
            # - doing so might reveal a bug,
            # - we might want to reuse the VM image, so should leave the fs clean.
            vm.poweroff()
        except FreeBSDVM.PanicException as e:
            if self.gdb_on_panic:
                self._gdb("-ex", f"thread {e.cpuid + 1}")
            raise e
        return {
            'lingering_jails': lingering_jails,
            'report_db_path': report_db_path,
            'report_txt_path': report_txt_path,
            'uname_a': uname_a,
        }

    def _report(self, *args):
        with open(Path.cwd() / "kyua-report.txt", 'r', errors='replace') as f:
            return pydoc.pager(f.read())

    actions = {
        'report': _report,
    }


class FreeBSDSrcCIBuildTask(FreeBSDRegressionTestSuiteBuildTask):
    # Use clean builds for CI.  Our build is underspecified and it's better not
    # to rely on incremental builds if the goal is to reliably test code
    # changes.  ccache will hopefully hide most of the overhead.
    clean = True


class FreeBSDRegressionTestSuiteCIVMImageTask(FreeBSDRegressionTestSuiteVMImageTask):
    inputs = {
        'build': FreeBSDSrcCIBuildTask,
    }


class FreeBSDRegressionTestSuiteCITask(FreeBSDRegressionTestSuiteTask):
    """
    Run the regression test suite in CI mode:
    - Raise warnings about unexpected skipped tests. XXX-MJ
    - Detect flakiness in tests and report it.
    - Look for witness warnings after test runs and report them. XXX-MJ
    - Look for resource leaks (e.g., dying jails).
    - Don't run gdb upon a kernel panic; include the panic info in the report.
    - Keep track of results over time; report newly skipped and added tests.
    - Detect kernel backwards compat breakage: XXX-MJ
      - Run the test suite with new kernel and old world.
      - Check for changes in the layout of important kernel structures, ioctl definitions, ...
    - Generate email reports.
    """
    name = "freebsd-regression-test-suite-ci"

    gdb_on_panic = False

    inputs = {
        'src': FreeBSDSrcGitCheckoutTask,
        'vm_image': FreeBSDRegressionTestSuiteCIVMImageTask,
    }

    outputs = {
        'email': EmailReport,
    }

    def run(self, ctx):
        branch = self.src.repo.checked_out_branch()
        runs_dir = Path.cwd() / "runs" / branch.replace('/', '-')
        with chdir(runs_dir):
            existing_runs = sorted(
                int(d.name) for d in Path.cwd().iterdir()
                if d.is_dir() and d.name.isdigit()
            )
        prev_run = existing_runs[-1] if existing_runs else None
        curr_run = (prev_run + 1) if prev_run is not None else 1

        hostname = os.uname().nodename

        report = f"Branch: {branch}\n"
        report += f"Root filesystem: {self.vm_image.image.filesystem}\n"

        def duration_line():
            h, rem = divmod(int(time.time() - start), 3600)
            m, s = divmod(rem, 60)
            elapsed = f"{h}h {m}m {s}s" if h else f"{m}m {s}s"
            return f"Duration: {elapsed}\n"

        # Actually run the test suite.
        try:
            start = time.time()
            outputs = super().run(ctx)
        except FreeBSDVM.PanicException as e:
            subject = (
                f"{hostname}: FreeBSD regression test suite: kernel panic "
                f"({branch})"
            )
            report += duration_line() + "\n"
            report += f"The VM panicked during the test run: {e.panicstr}\n\n"
            report += f"Stack trace:\n{e.backtrace}\n"

            gdb_bt = self._gdb_backtrace(e.cpuid)
            if gdb_bt is not None:
                report += f"\ngdb backtrace:\n{gdb_bt}\n"

            return {
                'email': EmailReport(
                    subject=subject,
                    body=report,
                ),
            }

        # Save this run's kyua.db for future comparisons.
        with chdir(runs_dir / str(curr_run)):
             shutil.copy2(outputs['report_db_path'], "kyua.db")

        report += duration_line()
        report += f"System: {outputs['uname_a']}\n\n"

        db = KyuaDB(outputs['report_db_path'])
        failing_tests = db.failed() + db.broken()
        flaky = []
        if failing_tests:
            info(f"Re-running {len(failing_tests)} failed/broken test case(s) to check for flakiness")

            with chdir(Path("./flaky-check")):
                self.parallelism = 1
                self.tests = " ".join(failing_tests)
                flaky_outputs = super().run(ctx)

            flaky_passed = set(KyuaDB(flaky_outputs['report_db_path']).passed())

            flaky = [t for t in failing_tests if t in flaky_passed]
            confirmed_failures = [t for t in failing_tests if t not in flaky_passed]

            if flaky:
                info("Potentially flaky tests (passed when run individually):")
                for test_id in flaky:
                    info(f"  {test_id}")
            if confirmed_failures:
                info("Confirmed failures (also fail when run individually):")
                for test_id in confirmed_failures:
                    info(f"  {test_id}")

        flaky_set = set(flaky)
        confirmed_failed = [t for t in db.failed() if t not in flaky_set]
        confirmed_broken = [t for t in db.broken() if t not in flaky_set]

        subject = f"{hostname}: FreeBSD regression test suite results #{curr_run} ({branch})"
        report += "The test run completed successfully, with "
        report += f"{len(db.passed())} passed, "
        report += f"{len(confirmed_failed)} failed, "
        report += f"{len(confirmed_broken)} broken, "
        report += f"{len(flaky)} flaky, and "
        report += f"{len(db.skipped())} skipped test cases.\n"

        # Compare with the previous run.
        if prev_run is not None:
            prev_db = None
            prev_db_path = runs_dir / str(prev_run) / "kyua.db"
            if prev_db_path.exists():
                try:
                    prev_db = KyuaDB(prev_db_path)
                except ValueError:
                    pass  # Ignore DB with incompatible schema.

            if prev_db is not None:
                prev_all = set(prev_db.all_tests())
                prev_skipped = set(prev_db.skipped())
                curr_all = set(db.all_tests())
                curr_skipped = set(db.skipped())

                newly_skipped = sorted(curr_skipped - prev_skipped)
                added_tests = sorted(curr_all - prev_all)

                if newly_skipped:
                    report += f"\nTests newly skipped (vs run #{prev_run}):\n"
                    for t in newly_skipped:
                        report += f"  {t}\n"

                if added_tests:
                    report += f"\nTests added since run #{prev_run}:\n"
                    for t in added_tests:
                        report += f"  {t}\n"

        for result, confirmed in [("Failed", confirmed_failed), ("Broken", confirmed_broken)]:
            if confirmed:
                report += f"\nConfirmed {result.lower()} test cases:\n"
                for test_id in confirmed:
                    report += f"  {test_id}\n"

        if flaky:
            report += "\nFlaky test cases (failed, but passed when run individually):\n"
            for test_id in flaky:
                report += f"  {test_id}\n"

        # Describe resource leaks.
        if len(outputs['lingering_jails']) > 0:
            report += "\nLingering jails after test run (potential resource leak):\n"
            for line in outputs['lingering_jails'].splitlines():
                report += f"  {line}\n"

        return {
            'email': EmailReport(
                subject=subject,
                body=report,
            ),
        }


class FreeBSDDTraceTestSuiteBuildTask(FreeBSDRegressionTestSuiteBuildTask):
    make_options = FreeBSDRegressionTestSuiteBuildTask.make_options + " WITH_DTRACE_TESTS="


class FreeBSDDTraceTestSuiteVMImageTask(FreeBSDRegressionTestSuiteVMImageTask):
    packages = " ".join([
        "binutils",
        "jq",
        "libxml2",
        "llvm",
        "nmap",
        "pdksh",
        "perl5",
    ])

    rc_kld_list = " ".join([
        "dtraceall",
        "dtrace_test",
        "kinst",
        "sctp"
    ])

    inputs = {
        'build': FreeBSDDTraceTestSuiteBuildTask,
    }


class FreeBSDDTraceTestSuiteTask(FreeBSDRegressionTestSuiteTask):
    """
    Boot a virtual machine and run the FreeBSD DTrace regression test suite.
    """
    name = "freebsd-dtrace-test-suite"

    parallelism = 1
    tests = "cddl/usr.sbin/dtrace"

    inputs = {
        'vm_image': FreeBSDDTraceTestSuiteVMImageTask,
    }


class CheriBSDSrcGitCheckoutTask(FreeBSDSrcGitCheckoutTask):
    name = "cheribsd-src-git-checkout"

    url = "https://github.com/CTSRD-CHERI/cheribsd"
    branch = "dev"


class CheriBSDSrcBuildTask(FreeBSDSrcBuildTask):
    name = "cheribsd-src-build"

    machine = "arm64/aarch64c"
    toolchain = "llvm-morello"
    kernel_config = "GENERIC-MORELLO-PURECAP"

    inputs = {
        'src': CheriBSDSrcGitCheckoutTask,
    }


class CheriBSDSrcBuildAndInstallTask(CheriBSDSrcBuildTask):
    make_targets = FreeBSDSrcBuildAndInstallTask.make_targets


class CheriBSDVMImageTask(FreeBSDVMImageTask):
    name = "cheribsd-vm-image"

    inputs = {
        'src': CheriBSDSrcGitCheckoutTask,
        'build': CheriBSDSrcBuildAndInstallTask,
    }


class CheriBSDVMBootTask(FreeBSDVMBootTask):
    name = "cheribsd-vm-boot"

    inputs = {
        'vm_image': CheriBSDVMImageTask,
    }


class EC2Provider:
    config: Config
    ssh_key_dir: Path

    def __init__(self, config: Config, region: str):
        # Lazy import since this takes a bit of time (~130ms on a Zen 4).
        try:
            import boto3
        except ImportError as e:
            raise ImportError("boto3 is required for EC2 tasks") from e

        self.config = config
        self.client = boto3.client('ec2', region)
        self.resource = boto3.resource('ec2', region)
        self.ssh_key_dir = self.config.workdir / "ec2-ssh-keys"

    def create_ssh_keypair(self, key_name: str, tag_value: str) -> Path:
        with chdir(self.ssh_key_dir):
            keyfile = Path(f"{key_name}.pem").resolve()
            if not keyfile.is_file():
                key_pair = self.resource.create_key_pair(
                    KeyName=key_name,
                    TagSpecifications=[{
                        'ResourceType': "key-pair",
                        'Tags': [
                            {'Key': "bricoler", 'Value': tag_value},
                        ],
                    }]
                )
                private_key = key_pair.key_material
                with keyfile.open('w', encoding='utf-8') as f:
                    f.write(private_key)
                keyfile.chmod(0o400)
            return keyfile

    def create_instance(
        self,
        image_id: str,
        instance_type: str,
        key_name: str,
        volume_size: int,
        tag_value: str,
    ):
        ami = self.ami_by_id(image_id)
        bdm = ami.get('BlockDeviceMappings')
        bdm[0]['Ebs']['VolumeSize'] = volume_size

        instances = self.resource.create_instances(
            ImageId=image_id,
            InstanceType=instance_type,
            KeyName=key_name,
            MinCount=1,
            MaxCount=1,
            BlockDeviceMappings=bdm,
            TagSpecifications=[{
                'ResourceType': "instance",
                'Tags': [{'Key': "bricoler", 'Value': tag_value}],
            }]
        )
        instance = instances[0]
        instance.wait_until_running()
        instance.reload()

        timeout = 300
        info(f"Waiting up to {timeout} seconds for instance {instance.id} to become ready")
        start_time = time.time()
        ec2_client = instance.meta.client
        while time.time() - start_time < timeout:
            response = ec2_client.describe_instance_status(
                InstanceIds=[instance.id],
                IncludeAllInstances=False
            )

            if response['InstanceStatuses']:
                status = response['InstanceStatuses'][0]
                instance_status = status['InstanceStatus']['Status']
                system_status = status['SystemStatus']['Status']

                if instance_status == "ok" and system_status == "ok":
                    # XXX-MJ also need to wait for ssh
                    return instance
            time.sleep(5)
        raise TimeoutError(f"Instance not ready after {timeout} seconds")

    def clean(self, tag_value: str = "*"):
        filters = [
            {'Name': "tag:bricoler", 'Values': [tag_value]},
        ]

        instances = self.resource.instances.filter(Filters=filters)
        for instance in instances:
            instance.terminate()
        for instance in instances:
            instance.wait_until_terminated()

    @functools.cache
    def ami_by_id(self, image_id: str) -> Dict[str, str]:
        response = self.client.describe_images(ImageIds=[image_id])
        images = response['Images']
        if len(images) == 0:
            raise ValueError(f"AMI {image_id} not found")
        return images[0]

    @functools.cache
    def freebsd_amis(self, owners: Tuple[str] = ("aws-marketplace",)) -> List[Dict[str, str]]:
        response = self.client.describe_images(
            Filters=[
                {'Name': "name", 'Values': ["FreeBSD*"]},
                {'Name': "state", 'Values': ["available"]},
            ],
            Owners=list(owners),
        )
        images = response['Images']
        images.sort(key=lambda x: x['CreationDate'], reverse=True)
        return images

    @functools.cache
    def instance_types(self):
        instance_types = []
        paginator = self.client.get_paginator('describe_instance_types')
        for page in paginator.paginate():
            instance_types.extend(page['InstanceTypes'])
        instance_types.sort(key=lambda x: x['InstanceType'])
        return instance_types


class EC2MetaTask(Task):
    parameters = {
        # XXX-MJ need a mechanism to set a default value for this from the config file
        'aws_region': TaskParameter(
            description="AWS region to use",
            default="us-east-1",
        ),
    }


class EC2LaunchTask(EC2MetaTask):
    """
    Launch an EC2 instance accessible via ssh.
    """
    name = "ec2-launch-freebsd"

    parameters = {
        'image_id': TaskParameter(
            description="AMI ID of the FreeBSD image to launch",
            required=True,
        ),
        'instance_type': TaskParameter(
            description="EC2 instance type to launch",
            required=True,
        ),
        'volume_size': TaskParameter(
            description="Size of the root volume in GiB",
            default=20,
        ),
    }

    def run(self, ctx):
        provider = EC2Provider(self.config, self.aws_region)
        key_name = "bricoler-key"
        keyfile = provider.create_ssh_keypair(
            key_name=key_name,
            tag_value=str(self.config.uuid),
        )
        instance = provider.create_instance(
            image_id=self.image_id,
            instance_type=self.instance_type,
            key_name=key_name,
            volume_size=self.volume_size,
            tag_value=str(self.config.uuid),
        )
        # XXX-MJ still need to ensure that the security group allows ssh access
        info(f"Instance launched: {instance.id}")
        info(f"SSH command: ssh -i {keyfile} ec2-user@{instance.public_dns_name}")
        return {}


class EC2CleanTask(EC2MetaTask):
    """
    Clean up EC2 resources created by bricoler.

    By default it only cleans up resources created in the current workdir; the
    "all" parameter can be used to clean up all resources created by bricoler
    using a given IAM account.
    """
    name = "ec2-clean"

    parameters = {
        'all': TaskParameter(
            description="Clean up all EC2 resources created by bricoler across all workdirs",
            default=False,
        ),
    }

    def run(self, ctx):
        provider = EC2Provider(self.config, self.aws_region)
        provider.clean(str(self.config.uuid) if not self.all else "*")
        return {}


class EC2ListAMIsTask(EC2MetaTask):
    """
    List FreeBSD AMIs available from the specified owner.
    """
    name = "ec2-list-freebsd-amis"

    parameters = {
        'owners': TaskParameter(
            description="Space-separated list of AMI owners to filter by",
            default="782442783595",  # FreeBSD community AMIs
        ),
    }

    def run(self, ctx):
        ctx.config.unlock()
        provider = EC2Provider(self.config, self.aws_region)
        amis = provider.freebsd_amis(tuple(self.owners.split()))
        rows = [(ami['ImageId'], ami['Name']) for ami in amis]
        headers = ('ImageId', 'Name')
        widths = [max(len(h), max((len(r[i]) for r in rows), default=0))
                  for i, h in enumerate(headers)]
        fmt = '  '.join(f'{{:<{w}}}' for w in widths)
        print(fmt.format(*headers))
        print(fmt.format(*('-' * w for w in widths)))
        for row in rows:
            print(fmt.format(*row))
        return {}


class EC2ListInstanceTypesTask(EC2MetaTask):
    """
    List all EC2 instance types in a given region.
    """
    name = "ec2-list-instance-types"

    parameters = {
        'min_ncpu': TaskParameter(
            description="Filter instance types by minimum number of CPUs",
            default=1,
        ),
        'min_memory': TaskParameter(
            description="Filter instance types by minimum memory (in MiB)",
            default=256,
        ),
    }

    def run(self, ctx):
        ctx.config.unlock()
        provider = EC2Provider(self.config, self.aws_region)
        instance_types = provider.instance_types()
        rows = []
        for it in instance_types:
            if it['VCpuInfo']['DefaultVCpus'] < self.min_ncpu:
                continue
            if it['MemoryInfo']['SizeInMiB'] < self.min_memory:
                continue
            rows.append((
                it['InstanceType'],
                str(it['VCpuInfo']['DefaultVCpus']),
                f"{it['MemoryInfo']['SizeInMiB'] / 1024:.1f}",
                ','.join(it['ProcessorInfo']['SupportedArchitectures']),
                it.get('Hypervisor', 'none'),
            ))
        headers = ('Name', 'vCPUs', 'Memory (GB)', 'Arch', 'Hypervisor')
        widths = [max(len(h), max((len(r[i]) for r in rows), default=0))
                  for i, h in enumerate(headers)]
        fmt = '  '.join(f'{{:<{w}}}' for w in widths)
        print(fmt.format(*headers))
        print(fmt.format(*('-' * w for w in widths)))
        for row in rows:
            print(fmt.format(*row))
        return {}


class OpenZFSGitCheckoutTask(GitCheckoutTask):
    """
    Clone the OpenZFS repository, or update an existing clone.
    """
    name = "openzfs-git-checkout"

    url = "https://github.com/openzfs/zfs"
    branch = "master"

    outputs = {
        'repo': GitRepository,
    }


class OpenZFSBuildTask(Task):
    """
    Build OpenZFS from a Git repository checkout.
    """
    name = "openzfs-build"

    parameters = {
        'clean': TaskParameter(
            description="Clean build artifacts before building",
            default=False
        ),
        'kasan': TaskParameter(
            description="Build with ASAN instrumentation (kernel module only)",
            default=False
        ),
        'kmsan': TaskParameter(
            description="Build with MSAN instrumentation (kernel module only)",
            default=False
        ),
        'kubsan': TaskParameter(
            description="Build with UBSAN instrumentation (kernel module only)",
            default=False
        ),
        'sysdir': TaskParameter(
            description="Path to the FreeBSD kernel source to compile against",
            default=Path("/usr/src/sys")
        ),
    }

    inputs = {
        'src': OpenZFSGitCheckoutTask,
    }

    outputs = {
        'user_stagedir': Path,
        'kmod_stagedir': Path,
    }

    def run(self, ctx):
        user_stagedir = Path("./install-user").resolve()
        user_stagedir.mkdir(parents=True, exist_ok=True)
        kmod_stagedir = Path("./install-kmod").resolve()
        kmod_stagedir.mkdir(parents=True, exist_ok=True)

        # Build and stage userspace components first.
        with chdir(self.src.repo.path):
            if not Path("./configure").is_file() or self.clean:
                self.run_cmd(["./autogen.sh"])
            if not Path("./Makefile").is_file() or self.clean:
                self.run_cmd([
                    "./configure",
                    "MAKE=gmake",
                    "--with-config=user",
                    "--enable-invariants",
                    "--enable-debug",
                ])
            self.run_cmd(["gmake", "-j", str(ctx.max_jobs)])
            self.run_cmd(["gmake", "install", f"DESTDIR={user_stagedir}"])

        # Now build the kernel module.
        with chdir(self.src.repo.path / "module"):
            if self.clean:
                self.run_cmd(["make", "-f", "Makefile.bsd", "clean"])
            cmd = [
                "make", "-s",
                "-j", str(ctx.max_jobs),
                "-f", "Makefile.bsd",
                "CC=cc",
                f"SYSDIR={self.sysdir}",
                "WITH_DEBUG=true"
            ]
            if self.kasan:
                cmd.append("WITH_KASAN=true")
            if self.kmsan:
                cmd.append("WITH_KMSAN=true")
            if self.kubsan:
                cmd.append("WITH_KUBSAN=true")
            self.run_cmd(cmd)

            self.run_cmd([
                "make", "-s",
                "-f", "Makefile.bsd",
                "install",
                f"KMODOWN={os.geteuid()}",
                f"KMODGRP={os.getegid()}",
                "KMODDIR=",
                "DEBUGDIR=",
                f"DESTDIR={kmod_stagedir}",
                "WITHOUT_DEBUG_FILES=",
            ])

        return {
            'user_stagedir': user_stagedir,
            'kmod_stagedir': kmod_stagedir,
        }


class OpenZFSTestSuiteFreeBSDSrcBuildTask(FreeBSDSrcBuildAndInstallTask):
    make_options = " ".join([
        "WITHOUT_LIB32=",
        "WITHOUT_TOOLCHAIN=",
        "WITHOUT_ZFS=",
    ])


class OpenZFSTestSuiteBuildTask(OpenZFSBuildTask):
    inputs = {
        'freebsd_build': OpenZFSTestSuiteFreeBSDSrcBuildTask,
    }

    outputs = OpenZFSBuildTask.outputs | OpenZFSTestSuiteFreeBSDSrcBuildTask.outputs

    def run(self, ctx):
        # XXX-MJ also needs to ensure that userspace is built against a sysroot
        # instead of the host.
        self.sysdir = self.freebsd_build.repo.path / "sys"
        return super().run(ctx) | self.freebsd_build.__dict__


class OpenZFSTestSuiteVMImageTask(FreeBSDVMImageTask):
    filesystem = FreeBSDVMImageFilesystem.UFS

    image_size = 50

    packages = " ".join([
        "bash",
        "devel/py-sysctl",
        "fio",
        "jq",
        "ksh93",
        "libunwind",
        "pamtester",
        "python3",
        "rsync",
        "sudo",
        "xxhash",
    ])

    sudo_users = "tests"

    inputs = {
        'build': OpenZFSTestSuiteBuildTask,
    }

    def run(self, ctx):
        mtree = self.build.metalog

        kmoddir = self.build.kmod_stagedir
        mtree.add_file(kmoddir / "openzfs.ko",
                       Path("boot/kernel/openzfs.ko"))
        mtree.add_file(kmoddir / "openzfs.ko.debug",
                       Path("usr/lib/debug/boot/kernel/openzfs.ko"))

        mtree.add_overlay(self.build.user_stagedir)

        return super().run(ctx)


class OpenZFSTestSuiteTask(FreeBSDVMBootTask):
    """
    Boot a virtual machine and run the OpenZFS test suite (ZTS).
    """
    name = "openzfs-test-suite"

    interactive = False
    ncpus = os.cpu_count() // 2
    memory = 1024 * (os.cpu_count() // 2)

    inputs = {
        'build': OpenZFSTestSuiteBuildTask,
        'vm_image': OpenZFSTestSuiteVMImageTask,
    }

    def run(self, ctx):
        disk_list = ""
        for disk in range(3):
            with open(f"disk{disk}", "wb") as f:
                f.truncate(50 * 1024 * 1024 * 1024)
            disk_list += f" disk{disk}"
        self.disk_list = disk_list

        # Symlink the kmod directory so that gdb can find it later.
        kmoddir = Path.cwd() / "kmoddir"
        kmoddir.unlink(missing_ok=True)
        kmoddir.symlink_to(self.build.kmod_stagedir)

        outputs = super().run(ctx)
        vm: FreeBSDVM = outputs['vm']
        if vm is None:
            raise ValueError(
                "Cannot run tests, VM must be run in non-interactive mode"
            )

        try:
            vm.boot_to_login()
            cmd = "/usr/local/share/zfs/zfs-tests.sh -v"
            vm.sendline(f"DISKS=\"vtbd1 vtbd2 vtbd3\" su -m tests -c \"{cmd}\"")
            vm.wait_for_prompt(timeout=10*3600)

            ssh = SSHCommandRunner(vm.vmrun.ssh_addr, vm.vmrun.ssh_key)
            ssh.scp_from("/var/tmp/test_results/current", Path.cwd() / "test_results")
        except FreeBSDVM.PanicException as e:
            if sys.stdin.isatty():
                self._gdb("-ex", f"thread {e.cpuid + 1}")
            raise e
        return outputs

    def _gdb(self, *args):
        kmoddir = Path(os.readlink(Path.cwd() / "kmoddir"))
        super()._gdb(*args, search_path=kmoddir)

    actions = {
        'gdb': _gdb,
    }


class Stress2VMImageTask(FreeBSDVMImageTask):
    """
    Build a FreeBSD VM image with the stress2 test suite installed.
    """

    image_size = 100

    inputs = {
        'src': FreeBSDSrcGitCheckoutTask,
        'build': FreeBSDSrcBuildAndInstallTask,
    }

    def run(self, ctx):
        mtree = self.build.metalog

        # Install the stress2 test suite to /stress2 in the image.
        mtree.add_overlay(self.src.repo.path / "tools/test/stress2", Path("stress2"))

        return super().run(ctx)


class Stress2Task(FreeBSDVMBootTask):
    """
    Boot a virtual machine and run the stress2 test suite.
    """
    name = "stress2"

    interactive = False
    ncpus = os.cpu_count() // 2
    memory = 1024 * (os.cpu_count() // 2)

    inputs = {
        'vm_image': Stress2VMImageTask,
    }

    def run(self, ctx):
        outputs = super().run(ctx)
        vm: FreeBSDVM = outputs['vm']
        if vm is None:
            raise ValueError(
                "Cannot run stress2, VM must be run in non-interactive mode"
            )

        try:
            vm.boot_to_login()
            # Add a stress2 user.  We should really do this with nuageinit.
            vm.sendline("pw useradd stress2 -m -s /bin/sh")
            vm.wait_for_prompt()
            vm.sendline("echo stress2 | make -C /stress2")
            vm.wait_for_prompt()
            vm.sendline("make -C /stress2 test")
            vm.wait_for_prompt()

            vm.poweroff()
        except FreeBSDVM.PanicException as e:
            if self.gdb_on_panic:
                self._gdb("-ex", f"thread {e.cpuid + 1}")
            raise e
        return {}


class FlatBuffersGitCheckoutTask(GitCheckoutTask):
    """
    Clone the FlatBuffers repository, or update an existing clone.
    """
    name = "flatbuffers-git-checkout"

    url = "https://github.com/google/flatbuffers"


class FlatBuffersBuildTask(Task):
    name = "flatbuffers-build"

    inputs = {
        'src': FlatBuffersGitCheckoutTask,
    }

    outputs = {
        'repo': GitRepository,
    }

    def run(self, ctx):
        with chdir(self.src.repo.path):
            self.run_cmd(["cmake", "-G", "Unix Makefiles"])
            self.run_cmd(["gmake", "-j", str(ctx.max_jobs)])
        return {'repo': self.src.repo}


class SyzkallerFlatBuffersGitCheckoutTask(FlatBuffersGitCheckoutTask):
    branch = "v23.5.26"


class SyzkallerFlatBuffersBuildTask(FlatBuffersBuildTask):
    inputs = {
        'src': SyzkallerFlatBuffersGitCheckoutTask,
    }


class SyzkallerGitCheckoutTask(GitCheckoutTask):
    """
    Clone the syzkaller repository, or update an existing clone.
    """
    name = "syzkaller-git-checkout"

    url = "https://github.com/google/syzkaller"
    branch = "master"
    shallow = False  # Some syzkaller tests require a full clone.


class SyzkallerBuildTask(Task):
    """
    Build syzkaller from a Git repository checkout.
    """
    name = "syzkaller-build"

    parameters = {
        'srcdir': TaskParameter(
            description="Path to kernel sources",
            type=Path,
        ),
        'presubmit': TaskParameter(
            description="Run presubmit checks before building",
            default=False,
        ),
        'test': TaskParameter(
            description="Run tests after building",
            default=True,
        ),
    }

    inputs = {
        'flatc': SyzkallerFlatBuffersBuildTask,
        'src': SyzkallerGitCheckoutTask,
    }

    outputs = {
        'bindir': Path,
        'repo': GitRepository,
    }

    def run(self, ctx):
        with chdir(self.src.repo.path):
            def make(*args, **kwargs):
                gmakeenv={
                    "PATH": str(self.flatc.repo.path) + ":" + os.environ.get("PATH"),
                    "GOMAXPROCS": str(ctx.max_jobs),
                }
                self.run_cmd(["gmake", *args], env=gmakeenv, **kwargs)
            if self.srcdir is not None:
                make("extract", f"SOURCEDIR={self.srcdir}")
                make("generate")
            make()
            if self.presubmit:
                make("presubmit")
            elif self.test:
                make("test")
        return {
            'bindir': self.src.repo.path / "bin",
            'repo': self.src.repo,
        }


class SyzkallerFuzzFreeBSDBuildTask(FreeBSDSrcBuildAndInstallTask):
    make_options = " ".join(["WITHOUT_LLDB=", "WITHOUT_LIB32="])

    def run(self, ctx):
        with open("SYZKALLER", "w") as f:
            f.write("# Added by bricoler\n"
                   f"include {self.kernel_config}\n"
                    "ident SYZKALLER\n"
                    "options COVERAGE\n"
                    "options KCOV\n")
            f.flush()
            self.kernel_config = str(Path.cwd() / "SYZKALLER")
            return super().run(ctx)


class SyzkallerFuzzFreeBSDVMImageTask(FreeBSDVMImageTask):
    rc_kld_list = " ".join([
        "cryptodev",
        "filemon",
        "ipsec",
        "ip_mroute",
        "pf",
        "sem",
        "tcp_rack",
    ])

    inputs = {
        'build': SyzkallerFuzzFreeBSDBuildTask,
    }


class SyzkallerFuzzFreeBSDTask(Task):
    """
    Run syzkaller against a FreeBSD target
    """
    name = "syzkaller-fuzz-freebsd"

    parameters = {
        'dashboard_addr': TaskParameter(
            description="Address of the syzkaller HTTP dashboard",
            default="0.0.0.0:8080",
        ),
        'debug': TaskParameter(
            description="Run syzkaller in debug mode with a single VM and verbose logging",
            default=False,
        ),
        'hypervisor': TaskParameter(
            description="Hypervisor to use for running the VM",
            type=VMHypervisor,
            default=VMHypervisor.BHYVE if BhyveRun.canrun() else VMHypervisor.QEMU,
        ),
        'verbosity': TaskParameter(
            description="Verbosity level for syzkaller logs",
            default=0,
        ),
        'vm_count': TaskParameter(
            description="Number of VMs to run in parallel (ignored in debug mode)",
            default=os.cpu_count() // 2,
        ),
        'vm_ncpu': TaskParameter(
            description="Number of CPUs to allocate to each VM",
            default=2,
        ),
        'vm_memory': TaskParameter(
            description="Amount of memory to allocate to each VM in MiB",
            default=2048,
        ),
        'zfs_dataset': TaskParameter(
            description="ZFS dataset to use for storing syzkaller workdir and VM images",
            type=str,
        )
    }

    inputs = {
        'freebsd_src': FreeBSDSrcGitCheckoutTask,
        'syzkaller': SyzkallerBuildTask,
        'vm_image': SyzkallerFuzzFreeBSDVMImageTask,
    }

    def run(self, ctx):
        hypervisor_args = {}
        image_path = None
        if self.hypervisor == VMHypervisor.BHYVE:
            hypervisor_args['bootrom'] = "/usr/local/share/uefi-firmware/BHYVE_UEFI.fd"

            if self.zfs_dataset is not None:
                def zfs_get(dataset, prop):
                    cmd = ["zfs", "get", "-H", "-o", "value", prop, dataset]
                    return self.run_cmd(cmd, capture_output=True).stdout.decode().strip()
                mountpoint = zfs_get(self.zfs_dataset, "mountpoint")
                if mountpoint == "none":
                    raise ValueError(f"ZFS dataset {self.zfs_dataset} is not mounted")
                # bhyve doesn't support transient disk snapshots, so we have to provide
                # a ZFS dataset to syz-manager that it can clone.
                hypervisor_args['dataset'] = self.zfs_dataset

                image_path = str(Path(mountpoint) / "syzkaller.img")
                shutil.copyfile(self.vm_image.image.path, image_path)
            else:
                image_path = self.vm_image.image.path
        else:
            # --enable-kvm is hard-coded in the QEMU parameters for FreeBSD
            # targets, so we have to do this fragile thing to remove it.
            hypervisor_args['qemu_args'] = ""

            image_path = self.vm_image.image.path

        objdir = self.vm_image

        workdir = Path.cwd() / "workdir"
        workdir.mkdir(exist_ok=True)

        machine = self.vm_image.image.machine.split('/', maxsplit=1)[1]
        params = {
            'target': f"freebsd/{machine}",
            'workdir': str(workdir),
            'type': f"{self.hypervisor.value.lower()}",
            'syzkaller': str(self.syzkaller.repo.path),
            'image': str(image_path),
            'http': self.dashboard_addr,
            'ssh_user': "root",
            'sshkey': str(self.vm_image.ssh_key),
            'procs': 2,
            'kernel_src': str(self.freebsd_src.repo.path),
            'kernel_obj': str(self.vm_image.objdir / "sys" / "SYZKALLER"),
            'vm': {
                'cpu': self.vm_ncpu,
                'mem': str(self.vm_memory) + "M",
                'count': self.vm_count,
            } | hypervisor_args,
        }

        # Write the parameters to a JSON config file.
        config = Path("syz-manager.cfg").resolve()
        with open(config, "w") as f:
            json.dump(params, f, indent=2)

        cmd = [
            self.syzkaller.bindir / "syz-manager",
            "-config", config,
            "-vv", str(self.verbosity)
        ]
        if self.debug:
            cmd.append("-debug")
        self.run_cmd(cmd)


class BenchmarkConfigTask(Task):
    """
    Configure the metrics collected by benchmark tasks.
    """
    name = "bench"

    parameters = {
        'metric_config': TaskParameter(
            description="Path to a JSON metric configuration file",
            type=Path,
        ),
        'sysctls': TaskParameter(
            description="A space-separated list of sysctl OIDs to sample "
                        "before and after each benchmark iteration",
            default="",
        ),
    }

    outputs = {
        'metrics': dict,
    }

    def run(self, ctx):
        metrics = {}
        config_path = self.metric_config
        if config_path is not None:
            with open(self.config.workdir / config_path) as f:
                metrics = json.load(f)
        if self.sysctls:
            metrics.setdefault("sysctl", []).append({
                "name": "sysctls",
                "oids": self.sysctls.split(),
            })
        return {'metrics': metrics}


class BenchmarkTask(Task):
    """
    Run benchmarks from a benchmark suite and collect metrics.
    Each individual suite subclasses this task.
    """
    parameters = {
        'benchmarks': TaskParameter(
            description="A space-separated list of benchmarks to run, "
                        "or the empty string to run all benchmarks",
            default="",
        ),
        'iterations': TaskParameter(
            description="Number of times to run each benchmark",
            default=1,
        ),
        'verbose': TaskParameter(
            description="Increase logging level",
            default=False,
        ),
    }

    inputs = {
        'bench': BenchmarkConfigTask,
    }

    _benchmarks: List[str] = []
    _default_metrics: Dict = {}

    @abstractmethod
    def _command(self, benchmark: str) -> List[str]:
        pass

    def run(self, ctx):
        coloredlogs.install(level="DEBUG" if self.verbose else "INFO")

        benchmarks = self.benchmarks.split() or self._benchmarks
        for name in benchmarks:
            if name not in self._benchmarks:
                raise ValueError(f"Unknown benchmark '{name}' in task '{self.name}'")

        # Don't load the default metrics if the user explicitly configured them
        if not self.bench.metrics:
            MetricRegistry.load_metrics(self._default_metrics)
        else:
            MetricRegistry.load_metrics(self.bench.metrics)

        workloads = {name: self._command(name) for name in benchmarks}
        results = run_workloads(workloads, self.build.repo.path, self.iterations,
                                self.verbose)

        # Add metadata describing the run.
        results["uname"] = os.uname().version
        results["host"] = os.uname().nodename
        results["ncpu"] = ncpu()
        results["date"] = datetime.now().isoformat(timespec="seconds")
        results["revision"] = self.build.repo.checked_out_revision()

        result_filename = f"{self.name}-{datetime.now().strftime('%d%m%Y-%H%M')}.json"
        results_dir = Path("./results")
        results_dir.mkdir(parents=True, exist_ok=True)
        result_path = results_dir / result_filename
        with result_path.open("w") as file:
            json.dump(results, file, indent=2)

        log.info(f"Wrote benchmarking results to '{result_filename}'")

        return {}


class WillItScaleGitCheckoutTask(GitCheckoutTask):

    name = "will-it-scale-git-checkout"

    url = "https://github.com/markjdb/will-it-scale"
    branch = "master"


class WillItScaleBuildTask(Task):

    name = "will-it-scale-build"

    inputs = {
        'src': WillItScaleGitCheckoutTask,
    }

    outputs = {
        'repo': GitRepository,
    }

    def run(self, ctx):
        if not self.skip:
            install_missing_packages(["gmake", "hwloc2"])
        with chdir(self.src.repo.path):
            self.run_cmd(["gmake", "-j", str(ctx.max_jobs)])
        return {'repo': self.src.repo}


class BenchWillItScaleTask(BenchmarkTask):

    name = "bench-will-it-scale"

    inputs = {
        'build': WillItScaleBuildTask,
    }

    _benchmarks = [
        f"{test}_{mode}"
        for test in [
            "context_switch1", "dup1", "eventfd1", "fallocate1", "fallocate2",
            "futex1", "futex2", "futex3", "futex4", "getppid1", "lock1", "lock2",
            "lseek1", "lseek2", "malloc_fill1", "malloc_fill2", "malloc1",
            "malloc2", "mmap1", "mmap2", "open1", "open2", "open3",
            "page_fault1", "page_fault2", "page_fault3", "pipe1", "poll1",
            "poll2", "posix_semaphore1", "pread1", "pread2", "pread3",
            "pthread_mutex1", "pthread_mutex2", "pthread_mutex3",
            "pthread_mutex4", "pthread_mutex5", "pwrite1", "pwrite2", "pwrite3",
            "read1", "read2", "read3", "read4", "readseek1", "readseek2",
            "readseek3", "sched_yield", "signal1", "tlb_flush1", "tlb_flush2",
            "tlb_flush3", "unix1", "unlink1", "unlink2", "write1", "writeseek1",
            "writeseek2", "writeseek3",
        ]
        for mode in ("processes", "threads")
    ]

    _default_metrics = {
        "sysctl": [
            {
                "name": "will-it-scale",
                "oids": [
                    "vm.stats.sys.v_swtch",
                    "vm.stats.sys.v_syscall",
                    "vm.stats.sys.v_trap",
                    "vm.stats.vm.v_vm_faults",
                ],
            },
        ],
    }

    def _command(self, benchmark):
        return [f"./{benchmark}", "-t", str(ncpu())]


class BenchFreeBSDSrcGitCheckoutTask(GitCheckoutTask):

    name = "bench-freebsd-src-git-checkout"

    url = "https://github.com/freebsd/freebsd-src"
    branch = "release/15.2.0"


class BenchFreeBSDSrcTask(BenchmarkTask):

    name = "bench-freebsd-src"

    inputs = {
        'build': BenchFreeBSDSrcGitCheckoutTask,
    }

    _benchmarks = ["buildworld", "buildkernel"]

    _default_metrics = {
        "sysctl": [
            {
                "name": "freebsd-src",
                "oids": [
                    "vm.stats.sys.v_swtch",
                    "vm.stats.sys.v_syscall",
                    "vm.stats.vm.v_forks",
                    "vm.stats.vm.v_vm_faults",
                ],
            },
        ],
    }

    def _command(self, benchmark):
        return ["make", "-j", str(ncpu()), "WITH_CLEAN=", benchmark]


#
# Features to add:
# - automatic bisection for build and test failures
# - sending mail upon completion of a task
#   - or, e.g., when syzkaller finds a new report
# - ability to skip dependent tasks
# - tasks to cross-build package repos
# - tasks to boot FreeBSD in different clouds
# - integration with project infrastructure, e.g., bugzilla, phabricator
#   - src builds could have an option to apply patches from phab/GH first, for instance
#
def _show_task(sched: TaskSchedule) -> None:
    target = sched.target

    # Task name and description.
    print(f"{target.name}:")
    if target.__class__.__doc__ is not None:
        print(target.__class__.__doc__.strip())
    print()

    # Dependency chain.
    def _dep_chain(node, depth=0):
        chain = [(node.task.name, depth)]
        for child in node.children.values():
            chain.extend(_dep_chain(child, depth + 1))
        return chain

    chain = _dep_chain(sched.schedule)
    if len(chain) > 1:
        print("Dependencies:")
        for name, depth in chain[1:]:
            print(f"  {'  ' * depth}{name}")
        print()

    # Actions.
    actions = target._chained_actions
    if len(actions) > 0:
        print("Actions:")
        for name in actions:
            print(f"  {name}")
        print()

    # Parameters grouped by task.
    if len(sched.parameters) == 0:
        return

    # Collect tasks in dependency order (target first, then dependencies).
    tasks_ordered = []
    seen = set()
    for node in sched.schedule:
        if node.task.name not in seen:
            tasks_ordered.append(node.task)
            seen.add(node.task.name)

    # Compute the column width across all parameters.
    width = 0
    for task in tasks_ordered:
        for name in task._chained_parameters:
            width = max(width, len(name) + 2)

    print("Parameters:")
    first_group = True
    for task in tasks_ordered:
        params = task._chained_parameters
        if len(params) == 0:
            continue

        if not first_group:
            print()
        first_group = False

        if task.name != target.name:
            print(f"  [{task.name}]")

        for name, param in params.items():
            binding = task.bindings.get(name)

            if param.choices is not None:
                choices = [_format_enum_value(c) for c in param.choices]
                type_str = ", ".join(choices)
            elif issubclass(param.type, Enum):
                choices = [_format_enum_value(m) for m in param.type]
                type_str = ", ".join(choices)
            else:
                type_str = param.typename

            if binding is not None:
                value_str = _format_enum_value(binding.value)
            else:
                value_str = str(param.default)

            match binding.source:
                case TaskParameterBinding.BindingType.DEFAULT: source = "default"
                case TaskParameterBinding.BindingType.COMMAND_LINE: source = "command-line"
                case TaskParameterBinding.BindingType.OVERRIDDEN: source = "overridden"

            desc = param.description
            if param.required and (binding is None or binding.value is None):
                desc += " (required)"

            print(f"  {name+':':<{width}} {desc}")
            print(f"  {'':>{width}} type: {type_str}")
            print(f"  {'':>{width}} value: {value_str} ({source})")


def _format_enum_value(val) -> str:
    """Format a value, stripping the class prefix from Enum members."""
    if isinstance(val, Enum):
        return val.name.lower()
    return str(val)


def main() -> int:
    config = Config()
    try:
        (args, action) = config.load(TaskMeta.lookup)
    except ValueError as e:
        print(f"usage error: {e}")
        return 1

    if not args.task:
        if args.show:
            print("Available tasks:")
            for task_name in TaskMeta.task_names():
                print(f"  {task_name}")
            for alias in config.aliases:
                print(f"  {alias['alias']} (alias for {alias['task']})")
            return 0
        elif args.list:
            for task_name in TaskMeta.task_names():
                print(task_name)
            for alias in config.aliases:
                print(alias['alias'])
            return 0
        else:
            config.usage()
            return 1

    if args.alias:
        config.add_alias(args.alias)
        return 0

    sched = TaskSchedule(config)
    if args.show:
        _show_task(sched)
    elif args.list:
        for task in sched.tasks.values():
            for name in task.__class__.get_parameter_keys():
                print(f"--{task.name}/{name}")
        for name in sched.target.__class__.get_action_names():
            print(f"{name}")
    elif action is not None:
        sched.run_action(action[0], action[1:])
    else:
        outputs = sched.run()
        for val in outputs.values():
            if isinstance(val, EmailReport):
                if config.mail_to is not None and config.mail_from is not None:
                    val.send(config.mail_to, config.mail_from)

    return 0
