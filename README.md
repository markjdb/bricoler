# bricoler

bricoler is a utility for running FreeBSD src development workflows.
The basic idea is to simplify common src development tasks by providing a framework to wrap operations like:
- building a FreeBSD src tree,
- constructing a VM image from the output of a build,
- booting the VM image (using QEMU, bhyve or RVVM),
- running things in the guest once it has booted.

-----

## Table of Contents

- [Installation](#installation)
- [Usage](#usage)
- [License](#license)

## Installation

On FreeBSD, preferably on CURRENT, run:

```sh
pkg install bricoler
```

There is a bricoler man page, so you can run `man bricoler` to get usage information and examples.

bricoler ships with a completion script for bash.
I find this very very useful.
If you use a different shell, please try adding a completion script for it and submit a PR.

Installing ccache is recommended, it will be used automatically.

bricoler prefers to run as a non-root user.
To enable running bhyve as a non-root user, make sure to install `libslirp` and add your user to the `vmm` group.
Note, the `vmm` group is only available on FreeBSD-CURRENT.

### Installation From Source

Make sure that Python 3, hatch and other dependencies are installed:

```sh
py="py$(pkg rall-depends python3 | sed -e s/^python// -e 's/-.*$//')"
pkg install python3 "$py-hatch" "$py-pip" "$py-sqlite3"
```

Use hatch to build bricoler:

```sh
hatch build
````

Install bricoler locally with:

```sh
pip install dist/bricoler-*.whl
```

This will install it to the `~/.local` prefix, so make sure that `~/.local/bin` is in your PATH.

## Usage

Example:

```sh
bricoler freebsd-regression-test-suite \
    --freebsd-regression-test-suite/memory=8192 \
    --freebsd-regression-test-suite/ncpus=8 \
    --freebsd-regression-test-suite/tests="sys/netpfil/pf sbin/pfctl" \
    --freebsd-src-git-checkout/url=/usr/src \
    --freebsd-src-build/kernel_config=GENERIC-KASAN
```

More extensive usage information can be found in the man page `man share/bricoler.1`.

## Benchmarks

bricoler can run benchmarks and collect various metrics while they're running. Each benchmark suite has its own task (e.g., `bench-will-it-scale`), with each benchmark
having a `*-build` task which builds the suite.:

```sh
bricoler bench-will-it-scale \
    --bench-will-it-scale/benchmarks=mmap1_processes \
    --bench-will-it-scale/iterations=40 \
    --bench/sysctls="vm.pmap.pde.promotions vm.pmap.pde.demotions"
```

Metrics can also be specified through a JSON configuration file passed using `--bench/metric_config`, e.g.:

```json
{
  "sysctl": [
    {
      "name": "vm stats",
      "oids": [
        "vm.pmap.pde.promotions",
        "vm.pmap.pde.demotions"
      ],
      "sampling_rate": 1000
    }
  ]
}
```

Each benchmark task comes with a set of predefined metrics that are tracked if no metrics were configured through the command-line or a saved alias.

## License

`bricoler` is distributed under the terms of the [BSD-2-Clause](https://spdx.org/licenses/BSD-2-Clause.html) license.
