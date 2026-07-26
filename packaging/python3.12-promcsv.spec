# RPM spec for promcsv, built against the python3.12 interpreter stack
# on Rocky/RHEL 8 or newer. Pure packaging: the payload is the sdist that
# `python3.12 -m build --sdist` produces from this repository.

%global srcname promcsv
%global python3 /usr/bin/python3.12
%global sitelib /usr/lib/python3.12/site-packages

# EL8's brp-python-bytecompile targets the distro's default interpreter, not
# python3.12; we byte-compile explicitly in %%install instead.
%undefine __brp_python_bytecompile

Name:           python3.12-promcsv
Version:        1.4.2
Release:        1%{?dist}
Summary:        Scrape Prometheus endpoints and export per-target CSV files
License:        Apache-2.0
URL:            https://github.com/bennybrit/promcsv.git
Source0:        %{srcname}-%{version}.tar.gz
BuildArch:      noarch

BuildRequires:  python3.12-devel
BuildRequires:  python3.12-pip
BuildRequires:  python3.12-setuptools
BuildRequires:  python3.12-wheel
BuildRequires:  systemd

Requires:       python3.12
Requires:       python3.12-requests
Requires:       python3.12-pyyaml
Requires(pre):  shadow-utils
%{?systemd_requires}

%description
promcsv scrapes a configured set of Prometheus /metrics endpoints on a fixed
interval and writes one CSV file per target per cycle. Files are optionally
gzip-compressed and uploaded to S3 or SFTP, with retention cleanup, a
status.json health file and full systemd integration (Type=notify watchdog).

The optional upload backends need extra Python packages that have no
python3.12 RPMs on EL8; install them with pip when used:
  S3:   /usr/bin/python3.12 -m pip install boto3
  SFTP: /usr/bin/python3.12 -m pip install paramiko

%prep
%setup -q -n %{srcname}-%{version}

%build
%{python3} -m pip wheel --no-deps --no-build-isolation -w pkgdist .

%install
%{python3} -m pip install --no-deps --no-index --no-build-isolation \
    --root %{buildroot} --prefix /usr pkgdist/*.whl
%{python3} -m compileall -q -s %{buildroot} %{buildroot}%{sitelib}/%{srcname}

install -D -m 0640 src/promcsv/data/config.example.yaml %{buildroot}%{_sysconfdir}/promcsv/config.yaml
install -d %{buildroot}%{_unitdir}
sed 's|/usr/local/bin/promcsv|%{_bindir}/promcsv|' src/promcsv/data/promcsv.service \
    > %{buildroot}%{_unitdir}/promcsv.service
install -D -m 0644 src/promcsv/data/promcsv.logrotate %{buildroot}%{_sysconfdir}/logrotate.d/promcsv
install -D -m 0600 src/promcsv/data/env %{buildroot}%{_sysconfdir}/promcsv/env
install -d %{buildroot}/var/data/promcsv

%pre
getent group promcsv >/dev/null || groupadd -r promcsv
getent passwd promcsv >/dev/null || \
    useradd -r -g promcsv -s /sbin/nologin -d /var/data/promcsv \
            -c "promcsv service" promcsv
exit 0

%post
%systemd_post promcsv.service

%preun
%systemd_preun promcsv.service

%postun
%systemd_postun_with_restart promcsv.service

%files
%license LICENSE
%doc README.md docs/USAGE.md
%{_bindir}/promcsv
%{sitelib}/%{srcname}/
%{sitelib}/%{srcname}-%{version}.dist-info/
%dir %attr(0750,root,promcsv) %{_sysconfdir}/promcsv
%config(noreplace) %attr(0640,root,promcsv) %{_sysconfdir}/promcsv/config.yaml
%config(noreplace) %attr(0600,root,root) %{_sysconfdir}/promcsv/env
%config(noreplace) %{_sysconfdir}/logrotate.d/promcsv
%{_unitdir}/promcsv.service
%dir %attr(0750,promcsv,promcsv) /var/data/promcsv

%changelog
* Sun Jul 26 2026 Benny Brit <benny.brit@gmail.com> - 1.4.2-1
- Releases are now built and published by GitHub Actions (PyPI Trusted
  Publishing); RPM built in a Rocky Linux 8 container
- Fix changelog weekday names

* Sun Jul 26 2026 Benny Brit <benny.brit@gmail.com> - 1.4.1-1
- Documentation restructure: slim README landing page + docs/USAGE.md manual

* Fri Jul 24 2026 Benny Brit <benny.brit@gmail.com> - 1.4.0-1
- Ship deployment files as package data with CLI --print-config/--print-unit/
  --print-logrotate/--print-env flags (self-sufficient wheel installs)
- Install /etc/promcsv/env credentials template (0600, noreplace)

* Thu Jul 23 2026 Benny Brit <benny.brit@gmail.com> - 1.3.0-1
- Initial RPM packaging (python3.12-promcsv) for Rocky/RHEL 8+
- Delivers CLI, systemd unit, logrotate snippet and /etc/promcsv/config.yaml
- Creates the promcsv service user and /var/data/promcsv on install
