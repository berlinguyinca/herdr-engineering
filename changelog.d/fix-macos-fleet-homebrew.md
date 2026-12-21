### Fixed: Mac fleet updates with Ansible Core

Ansible can load the Mac role on controllers without Homebrew collections. Package updates still require an idle host and enabled package management. Only missing formulae are installed, as the fleet user.
Hosts with a managed AutoSpec runtime leave the legacy ~/autospec checkout untouched.
