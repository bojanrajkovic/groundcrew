# Changelog

## [0.3.2](https://github.com/bojanrajkovic/groundcrew/compare/0.3.1...0.3.2) (2026-12-23)


### Bug Fixes

* **launchd:** stop the daemon when launchd stops the wrapper ([#55](https://github.com/bojanrajkovic/groundcrew/issues/55)) ([ff38db8](https://github.com/bojanrajkovic/groundcrew/commit/ff38db80936212d071b58e0bb794b31ba83f332a))
* **launchd:** use the longest stop timeout launchd allows ([#57](https://github.com/bojanrajkovic/groundcrew/issues/57)) ([0a79bdc](https://github.com/bojanrajkovic/groundcrew/commit/0a79bdc6d72d85665c923d4dc82b129391e44a76))

## [0.3.1](https://github.com/bojanrajkovic/groundcrew/compare/0.3.0...0.3.1) (2026-12-19)


### Bug Fixes

* **daemon:** apply a repo's GitHub opt-in without a restart ([#53](https://github.com/bojanrajkovic/groundcrew/issues/53)) ([411b6b9](https://github.com/bojanrajkovic/groundcrew/commit/411b6b9fb2fd00ce8ae0e6b052b81bd3c1540e4c))

## [0.3.0](https://github.com/bojanrajkovic/groundcrew/compare/0.2.0...0.3.0) (2026-12-18)


### Features

* **config:** add the GitHub trigger settings ([#49](https://github.com/bojanrajkovic/groundcrew/issues/49)) ([4983553](https://github.com/bojanrajkovic/groundcrew/commit/49835538eddb318bac69bad81a4feab3d29b0341))
* **daemon:** start sessions from /claude comments on GitHub ([#51](https://github.com/bojanrajkovic/groundcrew/issues/51)) ([d5f89e1](https://github.com/bojanrajkovic/groundcrew/commit/d5f89e18dfef27bcc5c9ccfbea03a20b6a82b865))
* **github:** read /claude commands and send follow-ups to sessions ([#50](https://github.com/bojanrajkovic/groundcrew/issues/50)) ([cdc7b17](https://github.com/bojanrajkovic/groundcrew/commit/cdc7b17d8866efb9e33ddf31a69d0ef8617494e0))


### Build

* **release:** tag releases with the bare version ([#47](https://github.com/bojanrajkovic/groundcrew/issues/47)) ([b172c79](https://github.com/bojanrajkovic/groundcrew/commit/b172c79c3e7695f02b0237f06bceaef6b6c546c7))

## [0.2.0](https://github.com/bojanrajkovic/groundcrew/compare/groundcrew-v0.1.0...groundcrew-v0.2.0) (2026-12-17)


### ⚠ BREAKING CHANGES

* **daemon:** PUSHOVER_TOKEN / PUSHOVER_USER no longer configure groundcrew itself. Set [notify].command (e.g. to contrib/notify-pushover, which reads those same variables from the inherited environment) and [hooks].post_pull (e.g. ["mise", "install"]) in config.toml.
* **config:** the registry default moved to ~/.config/groundcrew/repos.toml. Move an existing registry there before restarting the daemon on this version — a daemon that finds no registry sees an empty fleet and retires adopted supervisors once they go quiet.

### Features

* **add:** set a directory's settings from the command line ([f2e0456](https://github.com/bojanrajkovic/groundcrew/commit/f2e04565ddf0ccc7d1e58aacaae053b1be926ad1))
* **add:** set a directory's settings from the command line ([#29](https://github.com/bojanrajkovic/groundcrew/issues/29)) ([f2e0456](https://github.com/bojanrajkovic/groundcrew/commit/f2e04565ddf0ccc7d1e58aacaae053b1be926ad1))
* **add:** supervise directories git does not manage ([#26](https://github.com/bojanrajkovic/groundcrew/issues/26)) ([cf356c6](https://github.com/bojanrajkovic/groundcrew/commit/cf356c666bb2c401bd183baa4c5636eb18d3ee0c))
* Claude Code remote-control fleet daemon ([1ae45e6](https://github.com/bojanrajkovic/groundcrew/commit/1ae45e6359a28bb31a103f7ec45541bbe4418fa3))
* **claude_state:** add session address and best-effort title lookup ([#36](https://github.com/bojanrajkovic/groundcrew/issues/36)) ([e9b954f](https://github.com/bojanrajkovic/groundcrew/commit/e9b954fbb2d6b570ade1495ec3b9a8f157658219))
* **cli:** add `groundcrew sessions` to resolve ListAgents peers ([#38](https://github.com/bojanrajkovic/groundcrew/issues/38)) ([6b2596a](https://github.com/bojanrajkovic/groundcrew/commit/6b2596ab4f4c08767993d944b0cb48697fd42aa5))
* **cli:** add `groundcrew skills finding-peers` ([#39](https://github.com/bojanrajkovic/groundcrew/issues/39)) ([c57b11d](https://github.com/bojanrajkovic/groundcrew/commit/c57b11d046a97e93269a51ceca59c0037f33008a))
* **cli:** add `groundcrew spawn` to start a session from a script ([#44](https://github.com/bojanrajkovic/groundcrew/issues/44)) ([2ad7281](https://github.com/bojanrajkovic/groundcrew/commit/2ad7281ea675423b386c5c4403e2d9475661b599))
* **cli:** groundcrew logs, for a supervisor log worth reading ([#14](https://github.com/bojanrajkovic/groundcrew/issues/14)) ([80cb3a9](https://github.com/bojanrajkovic/groundcrew/commit/80cb3a9f7b294857d26de1272de28d61a38d2b1e))
* **config:** create_session_in_dir launch setting ([#16](https://github.com/bojanrajkovic/groundcrew/issues/16)) ([7da6c8a](https://github.com/bojanrajkovic/groundcrew/commit/7da6c8af11e35e711888920d69492d14b085db81))
* **config:** load settings from config.toml with per-repo overrides ([#7](https://github.com/bojanrajkovic/groundcrew/issues/7)) ([b0f113b](https://github.com/bojanrajkovic/groundcrew/commit/b0f113bc579d9da460cde7583e4c8dc760149fc2))
* **config:** per-repo settings live in the registry ([f24decc](https://github.com/bojanrajkovic/groundcrew/commit/f24decc6e1fcb07a9e271f66cd52ba8836c93b24))
* **config:** per-repo settings live in the registry ([#28](https://github.com/bojanrajkovic/groundcrew/issues/28)) ([f24decc](https://github.com/bojanrajkovic/groundcrew/commit/f24decc6e1fcb07a9e271f66cd52ba8836c93b24))
* **daemon:** command-only notifier and post-pull hook ([#10](https://github.com/bojanrajkovic/groundcrew/issues/10)) ([54c1051](https://github.com/bojanrajkovic/groundcrew/commit/54c1051e5ad593cbf48a7e7b1302f9d82eaea07f))
* **dist:** launchd templates, CI matrix, and install docs for strangers ([#12](https://github.com/bojanrajkovic/groundcrew/issues/12)) ([b4ad354](https://github.com/bojanrajkovic/groundcrew/commit/b4ad354ab9adebaaafc42eee8e31785f7b98f2e5))
* **platform:** port process inspection to psutil ([#11](https://github.com/bojanrajkovic/groundcrew/issues/11)) ([736142d](https://github.com/bojanrajkovic/groundcrew/commit/736142dd0d3c7928987b9a453a486a5e5721e7e3))
* **status:** add --json for machine-readable fleet headline fields ([#35](https://github.com/bojanrajkovic/groundcrew/issues/35)) ([56be200](https://github.com/bojanrajkovic/groundcrew/commit/56be200f4440c1ca47f55ec849be34ca6c99d3d3))
* **supervise:** cap supervisor log growth at spawn ([#15](https://github.com/bojanrajkovic/groundcrew/issues/15)) ([1111df9](https://github.com/bojanrajkovic/groundcrew/commit/1111df97ef9a19afb819461359eddfad8d6a3438))
* **supervise:** per-repo launch settings and args-drift convergence ([#8](https://github.com/bojanrajkovic/groundcrew/issues/8)) ([caa09f3](https://github.com/bojanrajkovic/groundcrew/commit/caa09f30cb0ca4b33620072deb9c8a00529ac6e8))
* **supervise:** replace a supervisor that lost its in-dir anchor ([#33](https://github.com/bojanrajkovic/groundcrew/issues/33)) ([4fd24bd](https://github.com/bojanrajkovic/groundcrew/commit/4fd24bd3ebfad6eb5b7dc4c4a7da73af65fbb468))
* **systemd:** optional alert when the daemon halts ([#41](https://github.com/bojanrajkovic/groundcrew/issues/41)) ([6429685](https://github.com/bojanrajkovic/groundcrew/commit/64296857e995b2ec8fb391bcd1fdf7bd9557a492))


### Bug Fixes

* **census:** a supervisor's sessions are the ones the bridge owns ([#32](https://github.com/bojanrajkovic/groundcrew/issues/32)) ([320d61b](https://github.com/bojanrajkovic/groundcrew/commit/320d61bb457856486780a9803cf3932583c088e4))
* **config:** actually honor [claude].bin ([84c3a25](https://github.com/bojanrajkovic/groundcrew/commit/84c3a25a735e6e8776f84f32a5bf4b414f6991c5))
* **config:** resolve override and root paths like the registry does ([#25](https://github.com/bojanrajkovic/groundcrew/issues/25)) ([ce72a44](https://github.com/bojanrajkovic/groundcrew/commit/ce72a44099ac80e9ab8b89e0a628ca6846e84f85))
* **daemon:** an idle in-dir session must not defer the freshness pull ([#20](https://github.com/bojanrajkovic/groundcrew/issues/20)) ([9b64b0e](https://github.com/bojanrajkovic/groundcrew/commit/9b64b0e75ddb26d1e1f85adb5cf1f8893e6e82bb))
* **daemon:** let journald carry the log level ([#13](https://github.com/bojanrajkovic/groundcrew/issues/13)) ([73b7bcc](https://github.com/bojanrajkovic/groundcrew/commit/73b7bcc38e3a5106b5f90261725a0f13b6b52ebb))
* **gitops:** decide parked by HEAD's upstream, not its name ([#43](https://github.com/bojanrajkovic/groundcrew/issues/43)) ([ea9c1c7](https://github.com/bojanrajkovic/groundcrew/commit/ea9c1c75ce2638c6db5ef36d3415f7b9b0b932c9))
* **migrate:** flush the migration report ([71e7d91](https://github.com/bojanrajkovic/groundcrew/commit/71e7d918732ef4765ea603e1ed0dfe8099c2a0ad))
* **migrate:** flush the migration report ([#31](https://github.com/bojanrajkovic/groundcrew/issues/31)) ([71e7d91](https://github.com/bojanrajkovic/groundcrew/commit/71e7d918732ef4765ea603e1ed0dfe8099c2a0ad))
* **supervise:** date an adopted supervisor from its process, not its adoption ([b432bc4](https://github.com/bojanrajkovic/groundcrew/commit/b432bc439ec401c85a8ab3153ec631ca3930a518))
* **supervise:** don't stop a supervisor that would abandon its sessions ([#19](https://github.com/bojanrajkovic/groundcrew/issues/19)) ([b291132](https://github.com/bojanrajkovic/groundcrew/commit/b2911322c631602883121fc03d43318fd969ebd2))
* **supervise:** tell the anchor session apart from a session doing work ([#21](https://github.com/bojanrajkovic/groundcrew/issues/21)) ([82434f6](https://github.com/bojanrajkovic/groundcrew/commit/82434f6d9c2db2ef12086d4ca8472ecb0724d18e))
* **systemd:** move OnFailure= to [Unit] ([#42](https://github.com/bojanrajkovic/groundcrew/issues/42)) ([406c58f](https://github.com/bojanrajkovic/groundcrew/commit/406c58f62d2ea552621116e54c2b996002b69d6f))
* **tests:** record startedAt after the child it describes exists ([#18](https://github.com/bojanrajkovic/groundcrew/issues/18)) ([9db04ac](https://github.com/bojanrajkovic/groundcrew/commit/9db04aca1570b4e3fd9d5f4d6e233cf08602165c))


### Refactoring

* **claude_state:** give the quiet gate one home ([52888a3](https://github.com/bojanrajkovic/groundcrew/commit/52888a33f36e4918c382038651684cbd76180434))
* **config:** rebuild validation on pydantic (ADR 0003) ([e362b30](https://github.com/bojanrajkovic/groundcrew/commit/e362b306eda3f8859c696624ca26a5658dbe3948))
* **daemon:** rewrite as the imperative shell ([26622c8](https://github.com/bojanrajkovic/groundcrew/commit/26622c875facab8cc74b62d4fe0bb4ce3fcf46c9))
* **daemon:** type repo warnings by kind with producer-owned lifecycle ([2d0d0c8](https://github.com/bojanrajkovic/groundcrew/commit/2d0d0c818b8050a1ce06f1eaaff198ae70554b8c))
* **gitops:** own the worktree deletion policy ([f055ea7](https://github.com/bojanrajkovic/groundcrew/commit/f055ea78bbcb01c6fb29568f399e3c37f605c3cd))
* **state:** typed fleet snapshot shared by daemon and status ([b6805c3](https://github.com/bojanrajkovic/groundcrew/commit/b6805c3d40efa582600618147ea3a2bec5791023))
* **supervise:** the supervised repo entity and its decision suite ([9fb5ddf](https://github.com/bojanrajkovic/groundcrew/commit/9fb5ddf525beffdf859b08ee11b481a8e522ca1e))
