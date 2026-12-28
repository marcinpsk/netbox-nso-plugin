# Changelog

<!-- version list -->

## v1.20.1 (2026-12-28)

### Bug Fixes

- **refusal**: Log an unreadable refusal and keep the readable ones
  ([`47dbde0`](https://github.com/marcinpsk/netbox-nso-plugin/commit/47dbde0deb22a2977742b784e200fe6e9b3f4109))

- **refusal**: Show stored refusals with the installed catalog
  ([`bc2ae1d`](https://github.com/marcinpsk/netbox-nso-plugin/commit/bc2ae1d975296b7b2698ac7ef931ed044ece6dcc))

- **refusal**: Store catalog text only and name the job with invalid evidence
  ([`8839224`](https://github.com/marcinpsk/netbox-nso-plugin/commit/8839224a311c4da826dfda2e4b33bd32a0c54761))

### Chores

- **deps**: Bump sqlparse from 0.6.0 to 0.6.1
  ([`f7a9aa8`](https://github.com/marcinpsk/netbox-nso-plugin/commit/f7a9aa844364dae987892e25416fa22d23ad950e))

- **deps**: Bump the python-minor-patch group with 2 updates
  ([`5ae6553`](https://github.com/marcinpsk/netbox-nso-plugin/commit/5ae6553d1411f5d90eba92f4e344384320e3cb08))

- **refusal**: Sync the refusal catalog with two ownership messages
  ([`d1915da`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d1915da0dcd15a58065351a8678a9ab343c64ab6))

### Continuous Integration

- Pin the joined adapter to 9177ebd
  ([`3ee0b8d`](https://github.com/marcinpsk/netbox-nso-plugin/commit/3ee0b8d28b4d67ccce1438f9a71257f2e400de05))

### Refactoring

- **delivery**: Delete delivery.deliver, which no production code calls
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`b49efd8`](https://github.com/marcinpsk/netbox-nso-plugin/commit/b49efd8b9e94529e8e3b35dbb43e7782552f7ce7))

### Testing

- Keep test jobs and cache keys away from the server
  ([#1954](https://github.com/marcinpsk/netbox-nso-plugin/pull/1954),
  [`db9bb2a`](https://github.com/marcinpsk/netbox-nso-plugin/commit/db9bb2a9cc5c450ebcbb8da36f5853a9ac88a58b))

- Keep test workers out of the worker lists of the server
  ([#1954](https://github.com/marcinpsk/netbox-nso-plugin/pull/1954),
  [`5e402f6`](https://github.com/marcinpsk/netbox-nso-plugin/commit/5e402f647e310bfef5861635a6f67b7cc4624b3a))

- **delivery**: Require the dripping response to start in the direct delivery test
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`1a0abbc`](https://github.com/marcinpsk/netbox-nso-plugin/commit/1a0abbcac291e1b22e9a9c739e0b4bcc3f4846cb))

- **delivery**: Start the deliver_now send budget after the audit and the render
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`3029e00`](https://github.com/marcinpsk/netbox-nso-plugin/commit/3029e00478a40d633449560397dec5a676867477))

- **delivery**: State that a direct key's send budget includes its preparation
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`77886cd`](https://github.com/marcinpsk/netbox-nso-plugin/commit/77886cd59a9d8b6e7cf70e181e732cbacba57998))

- **joined**: Pin the adapter that identifies stored refusals by message id
  ([`73cbdd1`](https://github.com/marcinpsk/netbox-nso-plugin/commit/73cbdd14cb1347398eb1a30ff603128b5b4353b3))

- **redis**: Write the replacement before the stale-key cleanup runs
  ([`045cd6c`](https://github.com/marcinpsk/netbox-nso-plugin/commit/045cd6cf13088f2ba2dc5b5ddf31649fc16b79b8))


## v1.20.0 (2026-12-26)

### Bug Fixes

- **adapter-client**: Refuse a retirement answer whose outcome is not a string
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`c5ee180`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c5ee180a84c4c79134c7d4239b0446fe9dff0183))

- **authz**: Read a device's management row by key and device
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`17d92b7`](https://github.com/marcinpsk/netbox-nso-plugin/commit/17d92b76d93a4b3b238938e81bfdc81e81b518d4))

- **deployment**: Bound the lock waits of a gate link attempt by its budget
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`785c88c`](https://github.com/marcinpsk/netbox-nso-plugin/commit/785c88c6ce97bcc8990563a65c76dfb475f6cc5c))

- **drain**: Count queued deletion authority as pending in the post-link kick
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`3c231aa`](https://github.com/marcinpsk/netbox-nso-plugin/commit/3c231aaeb271ef46613e670592aba5c48a152752))

- **drain**: Keep owed work and a link backoff after a late link_not_ready
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`4ec563c`](https://github.com/marcinpsk/netbox-nso-plugin/commit/4ec563c9f3ff5cf577cbfd9ef46326d30a713f78))

- **drain**: Read the pending scopes of a device in one statement
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`9b710f2`](https://github.com/marcinpsk/netbox-nso-plugin/commit/9b710f2ee40cfe2f2fe5aab5314f4956d869e13d))

- **drain**: Read the periodic drain candidates in one statement
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`f77c660`](https://github.com/marcinpsk/netbox-nso-plugin/commit/f77c660bf214ce506b94dbb3779f030fff2a48bd))

- **drain**: Request a link after link_not_ready only under the claim's control state
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`87370cf`](https://github.com/marcinpsk/netbox-nso-plugin/commit/87370cf70b4f8ac92ef0eaabf769d2d312552bcf))

- **link**: Bound the divergence request with lock_waits_until
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`6c910df`](https://github.com/marcinpsk/netbox-nso-plugin/commit/6c910df5d8a4ff305893c55ff943426354f52333))

- **link**: Bound the fast-path lock waits by the attempt budget
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`3ce7823`](https://github.com/marcinpsk/netbox-nso-plugin/commit/3ce78236037bd2753e7bdf135871796a7ed24508))

- **link**: Bound the pass's divergence lock wait and reload only the link state
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`cb07526`](https://github.com/marcinpsk/netbox-nso-plugin/commit/cb07526c75a11306fbb1da84d6f16d9180478f3e))

- **link**: Bound the Retry lock waits by the attempt budget
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`26df0dd`](https://github.com/marcinpsk/netbox-nso-plugin/commit/26df0dd8fbbb563a4d7d247dbb27985234ff4a33))

- **link**: Bound the tab's read-state lock and keep the pass's lock waits inside its deadline
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`4c07c0c`](https://github.com/marcinpsk/netbox-nso-plugin/commit/4c07c0c7adf3fb372e7753ce853dddd125f82505))

- **link**: Carry the pass start database time for skip stamps
  ([`167ed93`](https://github.com/marcinpsk/netbox-nso-plugin/commit/167ed9360091660213b32ebeae522963f03a998e))

- **link**: Check the link deadline before the kick reads the outbox
  ([`cbcc4be`](https://github.com/marcinpsk/netbox-nso-plugin/commit/cbcc4beca7fc17b9445f7ca9330eb4967bb2745e))

- **link**: Clear a waiter's backoff only when it is the one the freed identity read
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`298c00e`](https://github.com/marcinpsk/netbox-nso-plugin/commit/298c00e8846adc6fa704bacf32469fb303135a3e))

- **link**: Close review round 1 of the adapter link job
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`8c9620e`](https://github.com/marcinpsk/netbox-nso-plugin/commit/8c9620e54c13467f416b7f97b595be39d7367da1))

- **link**: Close review round 2 of the adapter link job
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`2f22b6f`](https://github.com/marcinpsk/netbox-nso-plugin/commit/2f22b6f8aed762b44f88272b8cda05e8591755c8))

- **link**: Close review round 3 of the adapter link job
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`470d3b7`](https://github.com/marcinpsk/netbox-nso-plugin/commit/470d3b7abcd89cd39bf4de087e487b92fe0182a3))

- **link**: Compare the sent addresses under the device row lock
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`b4df313`](https://github.com/marcinpsk/netbox-nso-plugin/commit/b4df313e0c762044ee17c90fb80b93a6b7e438ee))

- **link**: End the outbox kick after a web link at the link deadline
  ([`96f1f7b`](https://github.com/marcinpsk/netbox-nso-plugin/commit/96f1f7bfc110edbdae4e8813b24fdb1079b1ff00))

- **link**: Fail the fleet link run on a row that became owed
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`d65a639`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d65a639bacc35f6ca5fef60c742b380cb42881ee))

- **link**: Keep a failed link pass from skipping the drain and the sweep
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`07401e3`](https://github.com/marcinpsk/netbox-nso-plugin/commit/07401e35cee54e5d70ddd6804da6793d3f997cbd))

- **link**: Keep each lock skip in the rotation when the run times out
  ([`6c905c7`](https://github.com/marcinpsk/netbox-nso-plugin/commit/6c905c7089daa7a2ce4c383ea19d05aa47c951ae))

- **link**: Keep half of the link pass for retirements and owed links
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`c8582e5`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c8582e53c7546eab530efbfa8fe8abfd6a9ad437))

- **link**: Keep the cached device of a row reloaded for the same source
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`3499bac`](https://github.com/marcinpsk/netbox-nso-plugin/commit/3499baca05f054bdd14c336ec42e54397bf5040e))

- **link**: Keep the lock limit over the divergence UPDATE and reload the whole row
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`dc69bd1`](https://github.com/marcinpsk/netbox-nso-plugin/commit/dc69bd1c4109e35c08ece7ea43f87eb90ae4d971))

- **link**: Keep the Retry outcome true for a held waiter and a deleted row
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`d25dde8`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d25dde86d6a2fab839a60e311073786af6e03508))

- **link**: Lock only the management row in the divergence request and survive a deleted row in the
  tab ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`2d55a43`](https://github.com/marcinpsk/netbox-nso-plugin/commit/2d55a43f546b1f84df59b84fa155f0cb245d0526))

- **link**: Move a lock-skipped divergent row behind the others in the next pass
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`5eb26b8`](https://github.com/marcinpsk/netbox-nso-plugin/commit/5eb26b858dee1cd4e1efa5c6b418e06da38354e1))

- **link**: Move a lock-skipped retirement behind the others in the next pass
  ([`8728090`](https://github.com/marcinpsk/netbox-nso-plugin/commit/872809091f7de6f98fcff2dad2995be2aa2a89ce))

- **link**: Name each device that renders a management address in the claim footprint
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`8107902`](https://github.com/marcinpsk/netbox-nso-plugin/commit/810790212f79d10c1a51bcd4dbf4b7bbf0ec178f))

- **link**: Read rows before the inventory and reload the row after a divergence request
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`47f2f01`](https://github.com/marcinpsk/netbox-nso-plugin/commit/47f2f016c38df64e87600561a9a0c3b513c36a8c))

- **link**: Read the device addresses in a statement after the row lock
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`74c1313`](https://github.com/marcinpsk/netbox-nso-plugin/commit/74c1313145c1bd3db714be8b6aa1fe4cf45355ad))

- **link**: Read the skip clock before the deadline check in each pass
  ([`a33e0dd`](https://github.com/marcinpsk/netbox-nso-plugin/commit/a33e0dd2dd15419519b283b04b8d90216b48947d))

- **link**: Reload a divergent row only while it belongs to the device that was read
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`6883065`](https://github.com/marcinpsk/netbox-nso-plugin/commit/68830656b7b4def6e2c279886ce62e8ddbdd774a))

- **link**: Reload a row only while its device and NSO source are unchanged
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`541ddb4`](https://github.com/marcinpsk/netbox-nso-plugin/commit/541ddb4dc974452a3f5f7d90a491f7162555710f))

- **link**: Reload the whole tab row and compare the binding in the divergence request
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`6d08f3f`](https://github.com/marcinpsk/netbox-nso-plugin/commit/6d08f3f48f81e362ed1d2bea62dcaaa76b629293))

- **link**: Report a lock timeout in Retry as a warning
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`5902201`](https://github.com/marcinpsk/netbox-nso-plugin/commit/59022010cddd269941143d5bd8f9dfa5c73f82b0))

- **link**: Request a diverged link only for the row state the caller read
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`01cd92e`](https://github.com/marcinpsk/netbox-nso-plugin/commit/01cd92ed9551c918e3d54d414223edfaa77b1bab))

- **link**: Stamp a lock skip with the database time of its attempt
  ([`0b5d649`](https://github.com/marcinpsk/netbox-nso-plugin/commit/0b5d649ecc21ffa181ded58e09c249e1cf1d166b))

- **link**: Stamp each lock skip with the time of the skip
  ([`9656438`](https://github.com/marcinpsk/netbox-nso-plugin/commit/965643837c16c3f055b37358bcc1d853e8c2f129))

- **link**: Start the pass clock before its database read
  ([`baed7af`](https://github.com/marcinpsk/netbox-nso-plugin/commit/baed7afbe8a38d35adadb4077edda036e59db02b))

- **link**: Stop pass stages at the deadline and reload every link field
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`2e155ac`](https://github.com/marcinpsk/netbox-nso-plugin/commit/2e155ac9d4be20528052f30f85e481c1b321952a))

- **management**: Reload after a named save of an instance built with an existing key
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`11aca83`](https://github.com/marcinpsk/netbox-nso-plugin/commit/11aca83a108234746ca3dfd98e9a8eb7fe47e9bd))

- **management**: Reload after any save of an instance that has a primary key
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`81e7201`](https://github.com/marcinpsk/netbox-nso-plugin/commit/81e72012bebccde43ed0dc6a164e3e4638f51a42))

- **management**: Reload the link state with the demand after a management save
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`68d9d7c`](https://github.com/marcinpsk/netbox-nso-plugin/commit/68d9d7c7a4f6a8a87000224e796a6b1f97897bc7))

- **management**: Reload the onboard status with the link state after a save
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`066d991`](https://github.com/marcinpsk/netbox-nso-plugin/commit/066d991d5d790c862ead6875cc5ff93ad61e1885))

- **management**: Return the link demand that a management save raised
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`53ba00f`](https://github.com/marcinpsk/netbox-nso-plugin/commit/53ba00f9a0e9fe11b18e075eb346038a36fd9a94))

- **management**: Return the stored row after a save that can raise link demand
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`6e47440`](https://github.com/marcinpsk/netbox-nso-plugin/commit/6e47440ff278062e228dc77d7d0bcf183826a485))

- **opengrep**: Match keep_skips() by name in the rotation-skip exemption
  ([`7497d51`](https://github.com/marcinpsk/netbox-nso-plugin/commit/7497d51906f4714370956e8566f9d5a87ffe22a5))

- **signals**: Compare only the address fields a partial save writes
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`bb60c88`](https://github.com/marcinpsk/netbox-nso-plugin/commit/bb60c88ca2aff22cc6297fd9c0d42dcabe973aa1))

- **signals**: Ignore a partial device save that names no address field
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`fe788f5`](https://github.com/marcinpsk/netbox-nso-plugin/commit/fe788f5f8803394bf2f400890270712bc8911ff0))

- **signals**: Lock only the management row before a device address UPDATE
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`1b4bd0a`](https://github.com/marcinpsk/netbox-nso-plugin/commit/1b4bd0af26dd864224b8bde1c57e04398261a4d6))

- **signals**: Lock the management row before a device address UPDATE
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`bf2a916`](https://github.com/marcinpsk/netbox-nso-plugin/commit/bf2a91600c226ec7a61cca11065437a6c3e09deb))

- **signals**: Skip only a claim-held row in the address demand write
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`8af68bd`](https://github.com/marcinpsk/netbox-nso-plugin/commit/8af68bdec98f56ee9faf9ec26a5356f401129be5))

- **signals**: Write address demand only to the row locked before the UPDATE
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`308bbaf`](https://github.com/marcinpsk/netbox-nso-plugin/commit/308bbafdb72091b75afb006307dc642a775af2ab))

- **views**: Reload a management row only while it belongs to the page's device
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`93eab17`](https://github.com/marcinpsk/netbox-nso-plugin/commit/93eab172b59cedb7d0897807cdeb17a5bfd7dd1d))

- **views**: Reload the tab's row in the link request's transaction
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`bd96aa9`](https://github.com/marcinpsk/netbox-nso-plugin/commit/bd96aa99b39200ba7e1ededb3e18cd493f7bf68b))

### Chores

- **deps**: Bump jsdom
  ([`224565a`](https://github.com/marcinpsk/netbox-nso-plugin/commit/224565a081e51b99d3f1cb36a84cf9362a33c9b9))

- **deps**: Bump the python-minor-patch group with 2 updates
  ([`2126ad5`](https://github.com/marcinpsk/netbox-nso-plugin/commit/2126ad550c3504fa06211bf6a90c2d10e072e88c))

- **opengrep**: Match bare and module-qualified link attempts and bounds
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`4578557`](https://github.com/marcinpsk/netbox-nso-plugin/commit/4578557895d00ddf97fd63fafbb7fc9d086047c3))

### Continuous Integration

- Pin the joined adapter to 6474f65 on develop
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`706a119`](https://github.com/marcinpsk/netbox-nso-plugin/commit/706a1199e941b357eb67765730e40dabca36fb0f))

- Pin the joined adapter to 67a3340
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`2a6d676`](https://github.com/marcinpsk/netbox-nso-plugin/commit/2a6d6762c4c45b9dcd7e5d76dbd942a624c592da))

- Pin the joined adapter to cf1596c
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`08b8f2a`](https://github.com/marcinpsk/netbox-nso-plugin/commit/08b8f2aea83b7e00d631eb2e5c11f1a4c6f29e15))

### Documentation

- **readme**: End open provision attempts before the adapter link cutover
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`7061059`](https://github.com/marcinpsk/netbox-nso-plugin/commit/706105930eb50ebbbe580a95c4d3d52de64ca167))

- **readme**: Say that only the fleet --link run passes a provisioning row
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`0055d21`](https://github.com/marcinpsk/netbox-nso-plugin/commit/0055d21bd4703b51c13d6ede73f5c7a6892504bd))

### Features

- **link**: Link each management row to the adapter with one fenced link job
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`6efc9fd`](https://github.com/marcinpsk/netbox-nso-plugin/commit/6efc9fd786182175725e3d6200de65cd82ccdffe))

### Testing

- Start linked fixture rows through one helper
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`bf3c0e3`](https://github.com/marcinpsk/netbox-nso-plugin/commit/bf3c0e37abe1288b26d5cfe36041e06f1c101c2f))

- Start more linked fixture rows through the helper
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`c4b7a73`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c4b7a732f0e16ae4ae3cd8976ef126083e885af4))

- **contract**: Start the settlement feed cursor after the link's sync job
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`c02b9d3`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c02b9d3f492387ed2a7cb12be3fac48d9e9c6e63))

- **contract**: Wait for the link's sync job before the Apply preflight
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`4c8ab0b`](https://github.com/marcinpsk/netbox-nso-plugin/commit/4c8ab0b6d3973a6b5a03f2a081d890ddf83d075e))

- **contract**: Wait on the link's own sync job by its id
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`aab2bcf`](https://github.com/marcinpsk/netbox-nso-plugin/commit/aab2bcf608ae771b6cdbd3fcca78a2076bb41ad8))

- **drain**: Require the limit on each branch of the candidate statement
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`8757b77`](https://github.com/marcinpsk/netbox-nso-plugin/commit/8757b77571b85de67ab4c1791599826a1acca304))

- **jobs**: Assert the drain's own deadline, not a finished drain
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`67d6f63`](https://github.com/marcinpsk/netbox-nso-plugin/commit/67d6f634ca2a7c45e944ee5c7bea508858c626da))

- **jobs**: Keep the end-to-end send check in the slow-snapshot test
  ([`9188152`](https://github.com/marcinpsk/netbox-nso-plugin/commit/91881522d74ca5b0b1bedf21ea0d876994230cca))

- **link**: Cancel a holder until it ends and check the cancel reason
  ([`53b5dd9`](https://github.com/marcinpsk/netbox-nso-plugin/commit/53b5dd92c09e6e1f809430276a74c45626e33974))

- **link**: Cancel the lock wait of a holder whose setup timed out
  ([`5b6fb8d`](https://github.com/marcinpsk/netbox-nso-plugin/commit/5b6fb8d9904dba85621fb42d5611eef2b290069f))

- **link**: Cover a holder lock wait that starts after the setup timeout
  ([`a26c483`](https://github.com/marcinpsk/netbox-nso-plugin/commit/a26c483862efc3ea431f999020532a145a705131))

- **link**: Describe the address save lock without the device intent lock
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`75aed28`](https://github.com/marcinpsk/netbox-nso-plugin/commit/75aed280d6470fa1f290239571ca4281b7bdbcf2))

- **link**: Join each address-save worker before teardown
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`83f04cd`](https://github.com/marcinpsk/netbox-nso-plugin/commit/83f04cdec435b9d7a92ed775b46e96d95507ca63))

- **link**: Join each link test worker before its test tears down
  ([`d5d7496`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d5d74962fc8659a28cce8ec53ccc7f4fa0850a3c))

- **link**: Make two link tests reach the defects they name
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`309d3f5`](https://github.com/marcinpsk/netbox-nso-plugin/commit/309d3f5300c5a4cc57b9390604d62cd0c97169d1))

- **link**: Prove the worker cleanup and end lock holders that time out
  ([`e0de764`](https://github.com/marcinpsk/netbox-nso-plugin/commit/e0de7644cfcc9764e542f237ff8b402e45dd9d99))

- **link**: Release the held claim before the update worker joins
  ([`4898005`](https://github.com/marcinpsk/netbox-nso-plugin/commit/4898005ce14a1c8bc3de6b6748ea9e787283084c))

- **link**: Require a recorded link and fresh demand in the address record tests
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`b54d3c0`](https://github.com/marcinpsk/netbox-nso-plugin/commit/b54d3c01c99046e0bb3226f6e2f8a445f9b4eb50))

- **structure**: Review the conditional demand bump after link_not_ready
  ([#1930](https://github.com/marcinpsk/netbox-nso-plugin/pull/1930),
  [`f8dd033`](https://github.com/marcinpsk/netbox-nso-plugin/commit/f8dd03352e298b487609ab55d13ebadf2dfcd11d))


## v1.19.2 (2026-12-22)

### Bug Fixes

- **views**: Stop shadowing the messages import in validation loops
  ([`591c3b2`](https://github.com/marcinpsk/netbox-nso-plugin/commit/591c3b2fa448240f71dbfdae1d2df48bc5330125))

### Chores

- **deps**: Bump filelock from 4.2.1 to 4.3.0
  ([`ac79c56`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ac79c568f324297a66274187021333374c374c05))

### Documentation

- **opengrep**: State OpenGrep 2.2.0 as the tested version
  ([`962976d`](https://github.com/marcinpsk/netbox-nso-plugin/commit/962976d12bcf6068903635498a5fc992a5db83bf))


## v1.19.1 (2026-12-07)

### Bug Fixes

- **adapter-client**: Cut off only reads at the request limit and report the cut as request_limit
  ([`d0d16f7`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d0d16f7d3332f5e563519703a0a16e141399c945))

- **adapter-client**: Cut off the settlement reads that are sent as a POST
  ([`37915b5`](https://github.com/marcinpsk/netbox-nso-plugin/commit/37915b51a68f37d515be48fe3cfff64e4255d4f4))

- **adapter-client**: End an adapter request that is still in flight at its request limit
  ([`0357319`](https://github.com/marcinpsk/netbox-nso-plugin/commit/035731996ca74a066827535f720fac2f20f3f029))

- **adapter-client**: Refuse an answer that completes after the request limit
  ([`a2a2f7c`](https://github.com/marcinpsk/netbox-nso-plugin/commit/a2a2f7c2bb53f015a5117d4df709d57d09ae6c39))

- **delivery**: Check the send cutoff again when the send thread starts
  ([`63666ff`](https://github.com/marcinpsk/netbox-nso-plugin/commit/63666ff1d58d29047802658107772ff46f10f2f1))

- **delivery**: Measure the send-thread bound at the call, from an absolute cutoff
  ([`2e5cd16`](https://github.com/marcinpsk/netbox-nso-plugin/commit/2e5cd16b86a3e11443da33b078fac74ca38c708c))

- **drain**: Give drain_key an absolute deadline
  ([`8509ddc`](https://github.com/marcinpsk/netbox-nso-plugin/commit/8509ddc928ccfa127a4d8ef63f4e0635d47d902a))

- **drain**: Give push_now an absolute deadline too
  ([`c81e35e`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c81e35e0413670afd897536d3ffae97ea6a3a879))

- **drain**: Keep a lock skip for a key past the candidate window
  ([`05f8247`](https://github.com/marcinpsk/netbox-nso-plugin/commit/05f8247e53ca79efb9009d0298b162d0c86786ea))

- **drain**: Keep a lock skip while its key still owes a send
  ([`54bbc2b`](https://github.com/marcinpsk/netbox-nso-plugin/commit/54bbc2bc7d241a307576034f3d34bf27789ebc7a))

- **drain**: Keep a lock skip while its key still owes a send
  ([`9e374d4`](https://github.com/marcinpsk/netbox-nso-plugin/commit/9e374d4465082f3d9b2c7963bf8894cde3307a12))

- **drain**: Keep the interrupted key in the rotation also during its fallback stamp
  ([`186fe49`](https://github.com/marcinpsk/netbox-nso-plugin/commit/186fe49e93972c3ee27de91fb0e80c5ceab55bf1))

- **drain**: Measure the send budget after the pre-send revocation scan
  ([`5603ca9`](https://github.com/marcinpsk/netbox-nso-plugin/commit/5603ca9a54c1ec21d51a55abc801e37b3b622ab6))

- **drain**: Move the compaction rotation past keys that discovery reads
  ([`1cd3b24`](https://github.com/marcinpsk/netbox-nso-plugin/commit/1cd3b24223db6beda5f9381f910bc60e3cb1cf16))

- **drain**: Order a key whose claim the run's timeout interrupts as attempted
  ([`b2299ec`](https://github.com/marcinpsk/netbox-nso-plugin/commit/b2299ecf10102e55c2f31ce5b143681519601412))

- **drain**: Read skip retention in one statement
  ([`fa1a52c`](https://github.com/marcinpsk/netbox-nso-plugin/commit/fa1a52cd2335cf82e7e9b4ab07f662691a0b0a84))

- **drain**: Rotate a key whose fallback stamp failed for any reason
  ([`44cf3eb`](https://github.com/marcinpsk/netbox-nso-plugin/commit/44cf3eb729fa992d4daf20d00989936456ad85d7))

- **drain**: Rotate compaction past a key whose lock wait ends its share
  ([`53bf54a`](https://github.com/marcinpsk/netbox-nso-plugin/commit/53bf54a3dcb8fb882d3b88912a4d6331c24a790f))

- **drain**: Rotate lock-skipped keys past the batch limit and after a failed restamp
  ([`5c8aad7`](https://github.com/marcinpsk/netbox-nso-plugin/commit/5c8aad7dd1ad20e5c91c052b31f065d326b3b729))

- **drain**: Start the send deadline before the deployment admission
  ([`50e80f7`](https://github.com/marcinpsk/netbox-nso-plugin/commit/50e80f793b2b87f0404abee7f1a564f9e3f5948a))

- **jobs**: Bound lock waits, feed reads and pass shares in system jobs
  ([`20be0ce`](https://github.com/marcinpsk/netbox-nso-plugin/commit/20be0cec7c986812fc8117f093af9bbcf15479f1))

- **jobs**: Bound the inventory read and keep timeout unwinding free of writes
  ([`58b3b08`](https://github.com/marcinpsk/netbox-nso-plugin/commit/58b3b085c34745d0057bdfb69c35762c59ee1d79))

- **jobs**: Check the pruning deadline before each candidate
  ([`8fbf8b8`](https://github.com/marcinpsk/netbox-nso-plugin/commit/8fbf8b8df42a9019884572f2e8acf9d968b3eab2))

- **jobs**: Drain the outbox when the inventory read reaches its cutoff
  ([`a1ae796`](https://github.com/marcinpsk/netbox-nso-plugin/commit/a1ae796bc5e1f23b201b04d76a94d87fe9c34767))

- **jobs**: End a run at RQ's timeout even under a broad handler
  ([`ea54bb1`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ea54bb185eeb0a6bee7ad3446168d218d39ca8c8))

- **jobs**: End a run whose timeout a handler caught, and record its rotations
  ([`80c65e5`](https://github.com/marcinpsk/netbox-nso-plugin/commit/80c65e53e440848c5fec031ae42ba05a797656cc))

- **jobs**: End advisory lock waits at the pass deadline too
  ([`77d776b`](https://github.com/marcinpsk/netbox-nso-plugin/commit/77d776bd604fe5827d2d03aa9910def3a23332e7))

- **jobs**: End the link repair's adapter requests at its cutoff
  ([`5f2a6c7`](https://github.com/marcinpsk/netbox-nso-plugin/commit/5f2a6c7c074e206d4be041a619445a6b3516fe13))

- **jobs**: Give started settlement polls a feed grace and skip lock-timed-out rows
  ([`9cebc10`](https://github.com/marcinpsk/netbox-nso-plugin/commit/9cebc10333a2bfdf9a3f5c2a025986433a30e14a))

- **jobs**: Keep each lock skip in the carried rotation when it occurs
  ([`bbed257`](https://github.com/marcinpsk/netbox-nso-plugin/commit/bbed257688af5354489b28c89ca6ace91335c67b))

- **jobs**: Keep every plugin system job inside its RQ timeout
  ([`0863df2`](https://github.com/marcinpsk/netbox-nso-plugin/commit/0863df23fb9433d4d18f21e3cd68a214176c6f8d))

- **jobs**: Keep every rotation and each pass's share when a run overruns
  ([`ed75c79`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ed75c7976f854bd8eadc23e9d690dd49c2015f4b))

- **jobs**: Keep the outbox sends' time from held compaction candidates and held keys
  ([`3f0189d`](https://github.com/marcinpsk/netbox-nso-plugin/commit/3f0189d314bf2f0c80bb26a4363c5254480ec1de))

- **jobs**: Read the inventory on the job thread under its request limit
  ([`e210722`](https://github.com/marcinpsk/netbox-nso-plugin/commit/e2107228d08485809ba2f7faabc0a85271e3fac7))

- **jobs**: Record the rotations inside the timeout handler
  ([`cb18153`](https://github.com/marcinpsk/netbox-nso-plugin/commit/cb18153280316947954750cd535439b9442a583d))

- **jobs**: Repeat RQ's timeout alarm until the run ends
  ([`cef43c7`](https://github.com/marcinpsk/netbox-nso-plugin/commit/cef43c7eec0af52309155e861d35472a2ffe7bbd))

- **jobs**: Resolve the adapter settings before the inventory worker starts
  ([`7c2a039`](https://github.com/marcinpsk/netbox-nso-plugin/commit/7c2a039b07436bf3dd423c22dda59efe7a1a7a57))

- **jobs**: Run the settlement sweep when no snapshot budget is left
  ([`52a9268`](https://github.com/marcinpsk/netbox-nso-plugin/commit/52a9268949b8db95efe50fc39160290b0de007fc))

- **jobs**: Run the settlement sweep when the inventory read reaches its cutoff
  ([`4001c2a`](https://github.com/marcinpsk/netbox-nso-plugin/commit/4001c2aeeb173322aa90f698a6fd91dc60c659a6))

- **jobs**: Skip a lock-timed-out row in capped link repairs too
  ([`1c59171`](https://github.com/marcinpsk/netbox-nso-plugin/commit/1c591713829ad592f30eeb2d5a060dadc42e9434))

- **jobs**: Stop compaction candidate discovery at the run deadline
  ([`9efca7f`](https://github.com/marcinpsk/netbox-nso-plugin/commit/9efca7fbb760326da6722f912735b37f5c179328))

- **jobs**: Stop outbox compaction at the run deadline
  ([`38d473e`](https://github.com/marcinpsk/netbox-nso-plugin/commit/38d473e09e034dd9e86d3de358c985b535609f6f))

- **jobs**: Stop starting adapter requests at a hard run limit; reserve a repair share
  ([`fc4489f`](https://github.com/marcinpsk/netbox-nso-plugin/commit/fc4489f22fd57d1de1468d7f80f7d18a9ff08b8b))

- **middleware**: Match plugin paths under NetBox's BASE_PATH
  ([`8802e5f`](https://github.com/marcinpsk/netbox-nso-plugin/commit/8802e5f317034c8d606b6686e74b42196105346b))

- **models**: Keep a stale full save from restoring the adapter link error
  ([`262b04e`](https://github.com/marcinpsk/netbox-nso-plugin/commit/262b04e554adff104139de4f84a5902f9e481fb2))

- **opengrep**: Report a rotation save in a finally block after an else clause
  ([`0cd02dd`](https://github.com/marcinpsk/netbox-nso-plugin/commit/0cd02dda500272fb1000f99a170d09949699b077))

- **provision**: Keep a held tombstone from ending the fleet sweep
  ([`66f10a4`](https://github.com/marcinpsk/netbox-nso-plugin/commit/66f10a4c4453bb54620ae52c097181e0b99f3534))

- **provisioning**: Rotate the tombstone sweep past an attempt whose lock wait timed out
  ([`a4590ae`](https://github.com/marcinpsk/netbox-nso-plugin/commit/a4590ae2bf744c46700dd03a10ebd6ee03f8a9a6))

- **renderer-audit**: End a repair send's lock waits at the audit deadline
  ([`848a01c`](https://github.com/marcinpsk/netbox-nso-plugin/commit/848a01cdf59656e55c4303d8f48837d149381145))

- **renderer-audit**: Keep the two-minute send limit for each repair drain
  ([`6e0d0ed`](https://github.com/marcinpsk/netbox-nso-plugin/commit/6e0d0ed293de642dabb55224ee5fb9d7ddd62420))

- **retention**: Stop the batch before a record when the request limit has passed
  ([`f9d3bae`](https://github.com/marcinpsk/netbox-nso-plugin/commit/f9d3baec49602b8ed64e4c0f630f3eb700428e4a))

- **settlement**: Commit one new carrier before the deadline stops a pass
  ([`c4abf40`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c4abf40ca667e45fb00b65b61d430578522d1bcd))

- **settlement**: Report a pass whose evidence read stopped at the deadline as not drained
  ([`8bf1531`](https://github.com/marcinpsk/netbox-nso-plugin/commit/8bf1531c3e22b2a7e3c549c0235e5b646e3639e7))

- **settlement**: Stop the carrier commits at the poll's deadline
  ([`1bdd7fb`](https://github.com/marcinpsk/netbox-nso-plugin/commit/1bdd7fb88e2aac55aa052b4fd371ed77d11bbaca))

- **signals**: Check the link mapping before a sweep warning takes an attempt
  ([`17c56ec`](https://github.com/marcinpsk/netbox-nso-plugin/commit/17c56ec17a2cd23105b81acb1754f871e9c8a7ee))

- **signals**: Check the mapping before a later attempt's outcome
  ([`2b5a773`](https://github.com/marcinpsk/netbox-nso-plugin/commit/2b5a7732186766c095bf3a63be3d8fb0ab84c06a))

- **signals**: Clear the link error from the locked row after a successful attempt
  ([`c1ee994`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c1ee994c5df3993f7b21025cae2401b0943e5da9))

- **signals**: Compare the whole link mapping before sync-notify
  ([`ca961bf`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ca961bf839263c5e1cb54f3b994f5bc791331e10))

- **signals**: Confirm a link only for the mapping that it linked
  ([`80f4420`](https://github.com/marcinpsk/netbox-nso-plugin/commit/80f4420b8b3f5be3308fe523b85e778eff06c5a1))

- **signals**: Confirm a link only for the mapping the attempt linked
  ([`1d03dc3`](https://github.com/marcinpsk/netbox-nso-plugin/commit/1d03dc3730f34043555e80914d4b70d4eecba073))

- **signals**: Confirm no link whose mapping changed after its control push
  ([`6f264e5`](https://github.com/marcinpsk/netbox-nso-plugin/commit/6f264e51030a43b3ee9a5f0a2785d253f5ebd02a))

- **signals**: Discard a notify failure for a replaced mapping
  ([`626fbc8`](https://github.com/marcinpsk/netbox-nso-plugin/commit/626fbc8282410d6276b725aa9ee90f7d36259fd9))

- **signals**: Do not report a link whose row was deleted before the record
  ([`6ecc299`](https://github.com/marcinpsk/netbox-nso-plugin/commit/6ecc2997bbc5845564e7cd208f1d6269f56d17a3))

- **signals**: Include the adapter source epoch in the link mapping
  ([`8760690`](https://github.com/marcinpsk/netbox-nso-plugin/commit/8760690a6e5c60b44b8b8cdacdfbd8aa543295c3))

- **signals**: Include the adapter store incarnation in the link mapping
  ([`3d5fdf8`](https://github.com/marcinpsk/netbox-nso-plugin/commit/3d5fdf87a3dafda951ceccce4adf15a7c020b657))

- **signals**: Include the rekey fence in the link mapping
  ([`dc720be`](https://github.com/marcinpsk/netbox-nso-plugin/commit/dc720bea855820feef7bb587f01f1a27c0ea11b2))

- **signals**: Keep a later attempt's adapter link outcome
  ([`615e91d`](https://github.com/marcinpsk/netbox-nso-plugin/commit/615e91d964755826ca14d1292b63dcc018eec739))

- **signals**: Keep the rekey fence of a row a provision took mid-PATCH
  ([`3a21bc8`](https://github.com/marcinpsk/netbox-nso-plugin/commit/3a21bc80c9bcd10bb444971419ce728f514d6652))

- **signals**: Leave a provisioning row's mapping to the provision
  ([`72e1105`](https://github.com/marcinpsk/netbox-nso-plugin/commit/72e11058e4c57eebc7af8b8f9835821ea31768d2))

- **signals**: Let an attempt that records no outcome stop blocking earlier ones
  ([`4937c92`](https://github.com/marcinpsk/netbox-nso-plugin/commit/4937c92072e6d24a1a84dc6b7c1593d23a087e5b))

- **signals**: Let the adapter link attempt that started last record its outcome
  ([`9a13cc4`](https://github.com/marcinpsk/netbox-nso-plugin/commit/9a13cc4f56c7378b9bd2eb4a17cc499a67e0c305))

- **signals**: Record only the adapter link outcome that the attempt proved
  ([`a1cb849`](https://github.com/marcinpsk/netbox-nso-plugin/commit/a1cb8496a2756b0f2f29538e21643e48f95da6cc))

- **signals**: Register no device while provisioning owns the row
  ([`eae5a39`](https://github.com/marcinpsk/netbox-nso-plugin/commit/eae5a3989dd9bf86a0a87940bb8c4b0a85eb9af1))

- **switching**: Refuse an expired preparation before its push attempt
  ([`dffc532`](https://github.com/marcinpsk/netbox-nso-plugin/commit/dffc5324cf95cefc66c88c6edffc818efc07b40b))

- **sync-cache**: Check a link warning's mapping under the outcome lock
  ([`0a0b44c`](https://github.com/marcinpsk/netbox-nso-plugin/commit/0a0b44caaffce6845970476bec2478502b74a1ea))

- **sync-cache**: Discard a link warning about a mapping a link replaced
  ([`03d5a8f`](https://github.com/marcinpsk/netbox-nso-plugin/commit/03d5a8f8b991baa2193a72f7d2c63a38abc69b34))

- **sync-cache**: Drop the scheduled rekey retry and rotate a row the alarm interrupts
  ([`4795384`](https://github.com/marcinpsk/netbox-nso-plugin/commit/479538424c5b1b13c2531013dd5d77c1a4f68059))

- **sync-cache**: Fence an in-flight link callback when the sweep confirms its own warning
  ([`f4b8034`](https://github.com/marcinpsk/netbox-nso-plugin/commit/f4b80349eab3f4d1d5287d723f6794117e6f3b75))

- **sync-cache**: Fence the link repair on the full classified mapping
  ([`271ce84`](https://github.com/marcinpsk/netbox-nso-plugin/commit/271ce846a4ca7aaa4a13c17690e2d700bc279ce6))

- **sync-cache**: Keep the deferral branch and the audit deadline check outside the new handlers
  ([`81f49d2`](https://github.com/marcinpsk/netbox-nso-plugin/commit/81f49d2b1183039a07a4f1ff02626d59bb430bf8))

- **sync-cache**: Make the rekey retry safe and keep timed-out rows in the rotation
  ([`34ec112`](https://github.com/marcinpsk/netbox-nso-plugin/commit/34ec112c06b989a040e7678ecf3d685d4acc578b))

- **sync-cache**: Record a lock skip when the fallback attempt stamp times out
  ([`3c42065`](https://github.com/marcinpsk/netbox-nso-plugin/commit/3c42065bbedde41988041b9e03d17ce4f5869ad1))

- **sync-cache**: Rotate a row whose fallback attempt stamp failed for any reason
  ([`73fa7e5`](https://github.com/marcinpsk/netbox-nso-plugin/commit/73fa7e57462247b83092fb073074ee8f54d4c14f))

- **sync_cache**: Order the link repair by when the walk last reached a row
  ([`23f75bb`](https://github.com/marcinpsk/netbox-nso-plugin/commit/23f75bbd6c132967795d007decf4805318d5fb29))

- **sync_cache**: Put a lock-timed-out repair row last in the next tick
  ([`b4d0fc3`](https://github.com/marcinpsk/netbox-nso-plugin/commit/b4d0fc3cf91fda307ffdda872cc7e2a4015f0166))

- **views**: Confirm a link retry only by the latest attempt's own outcome
  ([`7678700`](https://github.com/marcinpsk/netbox-nso-plugin/commit/76787003c97dca2bd94970df01e07d041608a53a))

- **views**: Do not ask for a retry when the link's row was deleted
  ([`5460e67`](https://github.com/marcinpsk/netbox-nso-plugin/commit/5460e675abdba228dab4de2a16446ae69cb0ca68))

- **views**: Report a deleted row for every link retry outcome but success
  ([`8c6affe`](https://github.com/marcinpsk/netbox-nso-plugin/commit/8c6affe563a6f61f486ea0a3ea942f9908a3fc68))

- **views**: Report a deleted row for every unconfirmed link retry
  ([`ebd852e`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ebd852ef4b05db53db5c581f8f1c4eddadfc6048))

- **views**: Report a link retry that recorded no outcome as unconfirmed
  ([`565d806`](https://github.com/marcinpsk/netbox-nso-plugin/commit/565d806b20010b1055dabd25fa53198f7e7a6131))

- **views**: Report the link retry's own attempt, not the row's counters
  ([`7095887`](https://github.com/marcinpsk/netbox-nso-plugin/commit/70958875a8f67744c1b4c33a5c485422f2043e7b))

- **views**: Say so when a retried link succeeds but its record fails
  ([`7cc06f7`](https://github.com/marcinpsk/netbox-nso-plugin/commit/7cc06f745f845be4a30c1e81535efef2344480d9))

### Chores

- **ci**: Bump amannn/action-semantic-pull-request
  ([`ad29d78`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ad29d78d768a7972601afcd972e41a7e56cf1fa6))

- **ci**: Bump astral-sh/setup-uv
  ([`1ddb0ce`](https://github.com/marcinpsk/netbox-nso-plugin/commit/1ddb0ce2943104358a11eaac64ad6ca4a6d8163d))

- **ci**: Bump the actions group with 2 updates
  ([`4c0da0b`](https://github.com/marcinpsk/netbox-nso-plugin/commit/4c0da0b992837a3ff65dcc45516829bf91d5ea32))

- **deployment**: Name migration 0049 as the plugin migration head
  ([`3a47ac5`](https://github.com/marcinpsk/netbox-nso-plugin/commit/3a47ac5ad7281575f96c18963ba5412f4686fbdc))

- **deps**: Bump jsdom from 30.1.3 to 31.0.0
  ([`ff31ded`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ff31deda53b5dab81ef21dc0e8f586dae3bef894))

- **deps**: Bump mkdocs-material
  ([`1c77220`](https://github.com/marcinpsk/netbox-nso-plugin/commit/1c77220bef392d464145603ef71ab59b8357e3fa))

- **deps**: Bump postgres from 18 to 19 in /.devcontainer
  ([`cc29543`](https://github.com/marcinpsk/netbox-nso-plugin/commit/cc295439a217ca936ef4cbd5850cad2b3d81b376))

- **deps**: Bump ruff
  ([`ad4e888`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ad4e8883247b251b63a3197b0ee4ac793404cdd4))

- **deps**: Bump the js-minor-patch group with 2 updates
  ([`14c9843`](https://github.com/marcinpsk/netbox-nso-plugin/commit/14c9843ee32e3b55cd8b9965d6cea8a33bc558f7))

- **deps**: Bump the python-minor-patch group across 1 directory with 5 updates
  ([`6d495dc`](https://github.com/marcinpsk/netbox-nso-plugin/commit/6d495dc68178254bb66a41a184cc5d04aab920e7))

- **deps**: Bump vitest
  ([`4a948c3`](https://github.com/marcinpsk/netbox-nso-plugin/commit/4a948c37b8ff2b8764edaeaf01a9139fda293c7e))

- **opengrep**: Catch a progress stamp in finally after a try with else
  ([`4e461da`](https://github.com/marcinpsk/netbox-nso-plugin/commit/4e461da5facf1081430f9562aa8e1ba34d915d8b))

- **opengrep**: Flag a direct progress stamp in a finally block
  ([`4c5e7a8`](https://github.com/marcinpsk/netbox-nso-plugin/commit/4c5e7a8be253327faa89ceeb3d652769e07f63e2))

- **opengrep**: Flag a progress stamp in a finally block of a system-job loop
  ([`1ef96e6`](https://github.com/marcinpsk/netbox-nso-plugin/commit/1ef96e694737a8fc5b7c9abcf0e947d28235f4fd))

- **opengrep**: Flag a progress stamp in a finally block without an except clause
  ([`6001b27`](https://github.com/marcinpsk/netbox-nso-plugin/commit/6001b278c159673399e858eb7d46e8bdd7d7a57d))

- **opengrep**: Flag an assigned progress stamp in a finally block
  ([`ebc49fa`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ebc49fa18880a5338bceae6a2fc8549e726476fc))

- **opengrep**: Match a bare except handler when the try has an else clause
  ([`05a4ee5`](https://github.com/marcinpsk/netbox-nso-plugin/commit/05a4ee55f5199f7c4febc55d6ff0474413f08608))

- **opengrep**: Report a system job tick that saves its rotation in finally
  ([`ff05729`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ff05729cef7106a59a234b299a137eecb06167f4))

### Testing

- Give back the session's own lock_timeout after a test
  ([`fd5b340`](https://github.com/marcinpsk/netbox-nso-plugin/commit/fd5b340e5a3dcb70b065efa213d95bd4988f729d))

- Pin a rejected fallback stamp and the moved lock-timeout reset
  ([`8c4d43f`](https://github.com/marcinpsk/netbox-nso-plugin/commit/8c4d43fee5f8703eda7061548b60688f521e49a1))

- **adapter-client**: Pin the cutoff of the settlement observation read
  ([`62a5e54`](https://github.com/marcinpsk/netbox-nso-plugin/commit/62a5e5465b29570592a05cd1b6bf0dd23247f06d))

- **apply**: Expire the preview deadline at the drain audit's clock read
  ([`632d50d`](https://github.com/marcinpsk/netbox-nso-plugin/commit/632d50d5dc6dc12d9b288ac60e3effe45b023a64))

- **authz**: Pin the session statements of lock_waits_until
  ([`10ad408`](https://github.com/marcinpsk/netbox-nso-plugin/commit/10ad40844f6c0518c70fe5a9365a1a99a7129723))

- **delivery**: Prove the shortened send wait and the drained VLAN request
  ([`9b1cfc5`](https://github.com/marcinpsk/netbox-nso-plugin/commit/9b1cfc5c9cb79f8b1871b92228b4f038ebc4252c))

- **drain**: Assert that the paused key refused at the cutoff
  ([`8b7852e`](https://github.com/marcinpsk/netbox-nso-plugin/commit/8b7852edd66dd7e4fab75227295657cb4b7f06bd))

- **drain**: Check that skip retention removes duplicates in the database
  ([`84fa331`](https://github.com/marcinpsk/netbox-nso-plugin/commit/84fa3314f1424cd128276394a1af1908f7883e44))

- **drain**: Expect the compaction rotation in the quiesced-tick test
  ([`1d38d7c`](https://github.com/marcinpsk/netbox-nso-plugin/commit/1d38d7c8d75e2b2085e85b8a0d2fd89aa94c499f))

- **jobs**: Delete the scheduled RQ jobs of each private test queue
  ([`675b741`](https://github.com/marcinpsk/netbox-nso-plugin/commit/675b74143d6f8fda5cfcc4e2641fb74f72a89f67))

- **jobs**: Follow the system job run wrapper in three existing tests
  ([`72813ba`](https://github.com/marcinpsk/netbox-nso-plugin/commit/72813babdbd687485b3000c3d9b3808feeb1b298))

- **jobs**: Keep the coverage of a tick that returns after a caught timeout
  ([`67cb92a`](https://github.com/marcinpsk/netbox-nso-plugin/commit/67cb92a7ba86600b5c67a3f49eed74467e4adb6b))

- **jobs**: Let the timed-out inventory read use up its allowance
  ([`88e0e34`](https://github.com/marcinpsk/netbox-nso-plugin/commit/88e0e34c29713eeeefb1d3282e08f345faff4443))

- **jobs**: Make two deadline tests independent of budget and server settings
  ([`4ba6262`](https://github.com/marcinpsk/netbox-nso-plugin/commit/4ba626261dd5adc4f93998fbf5f843193a6daddd))

- **jobs**: Pin the inventory read to the job thread
  ([`d9379ba`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d9379ba16608dbef5ea81d7d51c0bd17e51fd707))

- **jobs**: Prove that the alarm itself ends the rotation save's wait
  ([`9b5c661`](https://github.com/marcinpsk/netbox-nso-plugin/commit/9b5c66163ce031cbf2bd1980ae3acc8ea8d0315e))

- **jobs**: Prove the cut inventory read reached the adapter
  ([`da41c1f`](https://github.com/marcinpsk/netbox-nso-plugin/commit/da41c1f54d9ebb1adb479f5728a2e507dda1aaf7))

- **jobs**: Raise the rotation-save alarm only once the save waits
  ([`811ea50`](https://github.com/marcinpsk/netbox-nso-plugin/commit/811ea5068a8e598365ea705869f15aea17a0e9e9))

- **jobs**: Raise the statement alarm only while the statement runs
  ([`be45c3e`](https://github.com/marcinpsk/netbox-nso-plugin/commit/be45c3ef8c8681d613d88ec73e1886a01abacf56))

- **jobs**: Send the overrun test's requests straight to its loopback server
  ([`8776d21`](https://github.com/marcinpsk/netbox-nso-plugin/commit/8776d21c452d3e098d0af85d1d8f3045994aee28))

- **middleware**: Pin that the sync-complete callback runs without a request transaction
  ([`7e19eb9`](https://github.com/marcinpsk/netbox-nso-plugin/commit/7e19eb9e820e1ec5e4a888dac4142fd8861da72d))

- **opengrep**: Pin the carry-in-finally match inside a nested block
  ([`bb42fec`](https://github.com/marcinpsk/netbox-nso-plugin/commit/bb42fece00496004823f11c480560e96b2d7b8fd))

- **opengrep**: Pin the stamp under a bare if in finally
  ([`40e48e2`](https://github.com/marcinpsk/netbox-nso-plugin/commit/40e48e26e8f1b0f24860348c1ba1fcf73d639414))

- **renderer-audit**: Follow the drain's audit into its admitted body
  ([`44b6271`](https://github.com/marcinpsk/netbox-nso-plugin/commit/44b627134fe472b566f918b74ba68615da328d1f))

- **retention**: Check the resume cursor before the deadline tests reuse it
  ([`94f06cb`](https://github.com/marcinpsk/netbox-nso-plugin/commit/94f06cb5728b05c30eaaeb676ff9f6c878e66675))

- **signals**: Cover the mapping check when a sweep warning records its outcome
  ([`4fc0045`](https://github.com/marcinpsk/netbox-nso-plugin/commit/4fc00453df0e21bbd6b7bb965a654303e08352e8))

- **signals**: Hold the management row while the adapter error record waits on it
  ([`3d8820c`](https://github.com/marcinpsk/netbox-nso-plugin/commit/3d8820c8b32b8dd5358b5bbceadcda80f88c71b2))

- **signals**: Pin that a skipped control push leaves the outcome number alone
  ([`ab32c30`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ab32c30aa37da73cbb938f0630474e0c19ecf04f))

- **signals**: Reach the re-onboard guard in the dead rekey test
  ([`1bcb61a`](https://github.com/marcinpsk/netbox-nso-plugin/commit/1bcb61a3c8903161ebdf6117aafd22811d8c412f))

- **views**: Pin the link retry's messages for a completed attempt
  ([`67455e5`](https://github.com/marcinpsk/netbox-nso-plugin/commit/67455e552eb330b1df0f92d15aa590323096cf84))


## v1.19.0 (2026-11-13)

### Bug Fixes

- **drain**: Dissolve an adapter delivery conflict and do not resend the refused request
  ([`0948536`](https://github.com/marcinpsk/netbox-nso-plugin/commit/0948536d4b5a808cba6e971c08dc403f2f6bc5b8))

- **drain**: Fingerprint a refusal by its deletion records and retry held authority
  ([`b7ce41d`](https://github.com/marcinpsk/netbox-nso-plugin/commit/b7ce41dd681e2226bea738fff06e1964ea3605a7))

- **intend**: Escape the adapter code in the Intend failure log
  ([`98e5bbf`](https://github.com/marcinpsk/netbox-nso-plugin/commit/98e5bbffcf820214f2fcb609c182792a178db0f4))

- **intend**: Ignore a push error that a later delivery superseded
  ([`db78db9`](https://github.com/marcinpsk/netbox-nso-plugin/commit/db78db9cbd7462bbb10933090d0179fb2ddd95bc))

- **intend**: Keep management delivery records out of the confirmation digest
  ([`ed395b8`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ed395b8f3f5a883e65db9920d8bb51535b3bce92))

- **intend**: Let a switching acknowledgement supersede a push error too
  ([`4fe5d84`](https://github.com/marcinpsk/netbox-nso-plugin/commit/4fe5d84a008b8771c008cf6606b0ce1d62202f1a))

- **intend**: List only viewable dependencies in the Intend preview
  ([`5eaf4b0`](https://github.com/marcinpsk/netbox-nso-plugin/commit/5eaf4b00ea63d547529d4c6ebb2a22ad59f2e844))

- **intend**: Name overlays by verbose name in Intend refusals
  ([`1ff078a`](https://github.com/marcinpsk/netbox-nso-plugin/commit/1ff078ab55ca36626bcf3b1f93c727fd00084b4d))

- **intend**: Name the busy adapter job in an Intend refusal
  ([`164bb05`](https://github.com/marcinpsk/netbox-nso-plugin/commit/164bb05cca9a4b63e6b194e1dff26aa29dfccb2c))

- **intend**: Offer Intend choices on route-policy root and redistribution rows
  ([`c852d07`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c852d07ac6228af901833f026f8f7a08bdaa2dba))

- **intend**: Offer the Intend choice on an IP prefix mismatch row
  ([`d6a80ac`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d6a80ac1263f8e68043c3db3b957acb476957e92))

- **intend**: Polish the Intend catalog and preview for operators
  ([`09ab40d`](https://github.com/marcinpsk/netbox-nso-plugin/commit/09ab40d58e37bccf6e04e2adf5b5711220653f2a))

- **intend**: Show the public adapter message in Intend refusals
  ([`59c1170`](https://github.com/marcinpsk/netbox-nso-plugin/commit/59c1170ba9ca29a0491665c63a16569ae473d8c8))

- **intend**: Write the plan that confirmation made under the writer locks
  ([`3037075`](https://github.com/marcinpsk/netbox-nso-plugin/commit/30370750b0e64d9b3fa30e68c72963f7661f4fcf))

- **render**: Key singleton overlay candidates on their one-to-one field
  ([`89f5c14`](https://github.com/marcinpsk/netbox-nso-plugin/commit/89f5c14b6f30c09f554aefda20a3b31a5cc33744))

- **signals**: Prefetch tagged VLANs for the switchport render
  ([`3ceb9d0`](https://github.com/marcinpsk/netbox-nso-plugin/commit/3ceb9d06dc72afcf02e47abfb6327c5addf2f16a))

### Chores

- **ci**: Bump amannn/action-semantic-pull-request
  ([`c5f84ca`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c5f84ca6b89bdb2cdac3da72b97c1f8c2e92f850))

- **ci**: Bump https://github.com/compilerla/conventional-pre-commit
  ([`cbee20b`](https://github.com/marcinpsk/netbox-nso-plugin/commit/cbee20be0e58c83c4923aa56cac91e2f17aa03ae))

- **ci**: Pin the joined adapter to ccc0f4e
  ([`4c1468f`](https://github.com/marcinpsk/netbox-nso-plugin/commit/4c1468fc0db899e572538c7855e74c5f4b4bdf52))

- **deployment**: Name migration 0048 as the plugin migration head
  ([`2e8bff8`](https://github.com/marcinpsk/netbox-nso-plugin/commit/2e8bff849f0643244e7b607e4cce4291aecfe3d3))

- **deps**: Bump the python-minor-patch group across 1 directory with 4 updates
  ([`5111a68`](https://github.com/marcinpsk/netbox-nso-plugin/commit/5111a68cd71a2cc059341e4e155bf18d6cd2fb1f))

- **deps**: Bump vitest
  ([`b17ab4c`](https://github.com/marcinpsk/netbox-nso-plugin/commit/b17ab4caa519bc0a83ee49821725f7d8c1ca8af8))

- **opengrep**: Read an overlay natural key through one helper
  ([`af2b299`](https://github.com/marcinpsk/netbox-nso-plugin/commit/af2b29986ce36e9af9509f4f1128b13a928aaf74))

- **opengrep**: Refuse AdapterError text in an Intend result
  ([`942902f`](https://github.com/marcinpsk/netbox-nso-plugin/commit/942902f98f6173c03b2ae87d972c33b0641f508c))

- **refusal**: Sync the refusal catalog with service-footprint-shared
  ([`9ac3f21`](https://github.com/marcinpsk/netbox-nso-plugin/commit/9ac3f2118e2048720231f1a3215ac1caa032d1cd))

### Code Style

- Merge a nested if into its elif for ruff 0.17.4 SIM102
  ([`d098264`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d09826495a96e83eef53f8e39e082ce1fa1f712b))

- Merge a nested if into its elif for ruff 0.17.4 SIM102
  ([`c07da33`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c07da333d67db69708e15a576dc380940279dcc0))

### Documentation

- **copilot**: Define the Apply confirmation selector
  ([`8810627`](https://github.com/marcinpsk/netbox-nso-plugin/commit/8810627adf6794740b622b8cb0dbfeae566aeb28))

- **copilot**: Qualify the Apply selector comparisons
  ([`99fafd2`](https://github.com/marcinpsk/netbox-nso-plugin/commit/99fafd2361e50a1b9f65eb57e3d0e4e4763ee275))

- **preflight**: Name delivery sections as candidate streams
  ([`a704ef3`](https://github.com/marcinpsk/netbox-nso-plugin/commit/a704ef318e11f2f94dbee9124f56448ee8546a4d))

### Features

- **intend**: Acquire native intent through candidate preflight and ordinary delivery
  ([`2990ef5`](https://github.com/marcinpsk/netbox-nso-plugin/commit/2990ef599b09627b0fa6209fda2fd70ac766666a))

- **intend**: Intend preview and confirm views with Differences selection
  ([`fe7bc88`](https://github.com/marcinpsk/netbox-nso-plugin/commit/fe7bc88e226645f29a817d79ab8c703c894a5052))

- **preflight**: Candidate preflight client with the adapter's delivery effect (#1788 P2b1)
  ([`63f406a`](https://github.com/marcinpsk/netbox-nso-plugin/commit/63f406a6279eff97b204ec41bc3131fbb275db52))

- **render**: Candidate-render seam for Intend (#1788 P2a)
  ([`88923d9`](https://github.com/marcinpsk/netbox-nso-plugin/commit/88923d9ce37cd0ee6b739cbb9cdfbdd09f64e8a2))

### Performance Improvements

- **differences**: Look up each row's Intend choices in an index
  ([`a525d65`](https://github.com/marcinpsk/netbox-nso-plugin/commit/a525d6543049b4c6b8e104ccc107596a335a0a4c))

- **intend**: Resolve an IP owner VRF inside the owner query
  ([`cd589af`](https://github.com/marcinpsk/netbox-nso-plugin/commit/cd589af32f4de3f8e07bc850ebdfa949267f0fc5))

- **intend**: Resolve Intend outcomes with a bounded query count
  ([`9c686db`](https://github.com/marcinpsk/netbox-nso-plugin/commit/9c686db91b512e9959c01bd4bc3e4e98143818dc))

- **intend**: Stop the contribution check at the first key that shows the row
  ([`a7b4aba`](https://github.com/marcinpsk/netbox-nso-plugin/commit/a7b4abaf34c48d2c2e37ea4b415ddf47532ee1aa))

- **intend**: Validate Intend tokens without Differences projections
  ([`609afe2`](https://github.com/marcinpsk/netbox-nso-plugin/commit/609afe274796adad397d8b071bbc8e2bb416b1f1))

- **render**: Load the identity relation once for candidate renders
  ([`fd7268c`](https://github.com/marcinpsk/netbox-nso-plugin/commit/fd7268cd28fa36302bb3f9b637538156555c4f3d))

### Refactoring

- **intend**: Read candidate natural keys through natural_key_fields
  ([`40a016e`](https://github.com/marcinpsk/netbox-nso-plugin/commit/40a016e83f324a64e292436e50bbd245441c54ee))

### Testing

- **drain**: A re-own during a held refusal sends a new request
  ([`1c0eadb`](https://github.com/marcinpsk/netbox-nso-plugin/commit/1c0eadbce55d09780c289b826da939e0227675ba))

- **render**: Deep-copy candidate values in the render purity check
  ([`7ea0ecf`](https://github.com/marcinpsk/netbox-nso-plugin/commit/7ea0ecfa531ff18000f759f170b80d8cfd644f67))

- **render**: Fail the acceptance-time check when it checks nothing
  ([`0854397`](https://github.com/marcinpsk/netbox-nso-plugin/commit/08543979870739691c534ac3e2f88cb01adfe966))


## v1.18.0 (2026-11-10)

### Bug Fixes

- **apply**: An unsent preview is not an in-flight manual attempt
  ([`9bb301d`](https://github.com/marcinpsk/netbox-nso-plugin/commit/9bb301d3465c2e6a63124d22c83c252512e302fc))

- **apply**: Ask for a fresh preview when the stored preflight is invalid
  ([`23df246`](https://github.com/marcinpsk/netbox-nso-plugin/commit/23df246fda05062c1d3b8c23b5f357c54dd91896))

- **apply**: Map only a preflight store failure to the preview refusal
  ([`0a0c2e2`](https://github.com/marcinpsk/netbox-nso-plugin/commit/0a0c2e297e14b6c7160f3d2e1558303db324a738))

- **apply**: Mark pre-ledger attempts so a failed preview preflight does not block
  ([`1eba456`](https://github.com/marcinpsk/netbox-nso-plugin/commit/1eba4560e92f67f626c17d828f6ab2f1b41a50ca))

- **apply**: Never start the Apply preview from the page URL
  ([`8a84eac`](https://github.com/marcinpsk/netbox-nso-plugin/commit/8a84eaca4d6a327643788addeffca4f2686d8d96))

- **apply**: Resolve snapshot footprints with one route-policy lookup
  ([`5dd5a11`](https://github.com/marcinpsk/netbox-nso-plugin/commit/5dd5a1192e419e4170bd09d806ec619378ab145c))

- **apply**: Roll back a confirm whose send claim fails
  ([`10df9ae`](https://github.com/marcinpsk/netbox-nso-plugin/commit/10df9aee7561b1681afe6698df0aafa9a2804ffe))

- **apply**: Stall settlement when a replay has no valid stored preflight
  ([`8437122`](https://github.com/marcinpsk/netbox-nso-plugin/commit/84371222fa11879d69935f2675fb4fe54d79c3d5))

- **apply**: Stall settlement when a replayed answer contradicts the stored one
  ([`cf1a8a3`](https://github.com/marcinpsk/netbox-nso-plugin/commit/cf1a8a3e9ef0603e1ce55c8df4620d4d4edf9b40))

- **apply**: Wait for the operator after a stale preflight admission
  ([`f125024`](https://github.com/marcinpsk/netbox-nso-plugin/commit/f125024ce43a852167deab8b380f1baf113881af))

- **deployment**: Require migration 0043 as the plugin migration head
  ([`b9f8105`](https://github.com/marcinpsk/netbox-nso-plugin/commit/b9f810597370ee0c866fe99e0c2b36bb0a5b6623))

- **probe**: Promote and claim the probe send in one transaction
  ([`5b2ba6b`](https://github.com/marcinpsk/netbox-nso-plugin/commit/5b2ba6b776cf7ec99633a2cb97d1c7c1efba7c40))

- **retention**: Keep pre-ledger attempts out of the unsent-preview prune
  ([`1c4ed8a`](https://github.com/marcinpsk/netbox-nso-plugin/commit/1c4ed8abe997c181f4f30f104dfc3ef64b9b435b))

- **settlement**: Refuse journal evidence that contradicts its admission
  ([`c5ea9ed`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c5ea9ed383581b403cdc073ba5465ebb7d98e3ec))

### Chores

- **ci**: Bump astral-sh/setup-uv
  ([`14608b0`](https://github.com/marcinpsk/netbox-nso-plugin/commit/14608b0ed54965c0f2cd18bb8c870c426e024b7c))

- **ci**: Let dependabot update pre-commit hook revisions
  ([`5b0562a`](https://github.com/marcinpsk/netbox-nso-plugin/commit/5b0562a5d9ef8f24d7212bbcccd03fc18f7eb757))

- **deps**: Bump the python-minor-patch group with 3 updates
  ([`7b5db58`](https://github.com/marcinpsk/netbox-nso-plugin/commit/7b5db5828791d5f1eead9b3ade8fea228098b074))

### Continuous Integration

- **contract**: Answer the preflight dry-runs in the live adapter job
  ([`07e9812`](https://github.com/marcinpsk/netbox-nso-plugin/commit/07e9812a58535f3bfd3d88b52c6d6c0c1ab0d761))

- **test**: Pin the joined adapter to 9574dd34
  ([`64d1cbe`](https://github.com/marcinpsk/netbox-nso-plugin/commit/64d1cbeb201815b0c06f3f900215ad4f07803643))

- **test**: Pin the joined adapter to c8bff0f
  ([`35291bf`](https://github.com/marcinpsk/netbox-nso-plugin/commit/35291bf6392c7fda46d981ef3dfbd17d03faa752))

- **test**: Pin the joined adapter to d251f51
  ([`4ed5be4`](https://github.com/marcinpsk/netbox-nso-plugin/commit/4ed5be4b0b5adb2f38b385d2fa5b87f633c21e47))

- **test**: Pin the joined adapter to e8ac0e0
  ([`e014572`](https://github.com/marcinpsk/netbox-nso-plugin/commit/e014572f03b2d659d7e735805c26b55daf23c56a))

- **test**: Pin the joined adapter to f81c91c
  ([`0a28290`](https://github.com/marcinpsk/netbox-nso-plugin/commit/0a28290bca111c6f86d8508b89c34a8d09f9c26e))

- **test**: Pin the joined adapter to fea813e
  ([`2e4b9a3`](https://github.com/marcinpsk/netbox-nso-plugin/commit/2e4b9a3b27ed3da1d4c93fa37e2b1377c7611d5b))

- **test**: Split each NetBox lane into four shards with current durations
  ([`df313bf`](https://github.com/marcinpsk/netbox-nso-plugin/commit/df313bfb649942cf21575e60ca50273aaf08016b))

### Documentation

- **copilot**: List the apply-preflight endpoint and the Apply preflight contract
  ([`4e72868`](https://github.com/marcinpsk/netbox-nso-plugin/commit/4e7286897cc6dcf067cfc8b85fb4a6e9fee1c77b))

### Features

- **apply**: Gate manual Apply on the adapter preflight
  ([`7639b09`](https://github.com/marcinpsk/netbox-nso-plugin/commit/7639b09195e634a0dcf328c7f6371bf4fc0f3215))

- **apply**: Show preflight verdicts as labelled stream badges
  ([`3fe4a14`](https://github.com/marcinpsk/netbox-nso-plugin/commit/3fe4a14e065eac93ab7d230fb71d06e995e4e610))

### Performance Improvements

- **retention**: Serve the prune batch from the attempt prune index
  ([`2c798ce`](https://github.com/marcinpsk/netbox-nso-plugin/commit/2c798cef461a6895dcd1d399a5bb2ad3338c0016))

### Testing

- **apply**: Bind each fixture preflight to its own identity
  ([`afb782e`](https://github.com/marcinpsk/netbox-nso-plugin/commit/afb782e2ca5c49732258c087b50086aadb51ad1b))

- **apply**: Cover the stream verdict reason rule alone
  ([`3df62c0`](https://github.com/marcinpsk/netbox-nso-plugin/commit/3df62c0cc6ea5cca4bcdfba7386c50542b9a091c))

- **apply**: Drop a schema check that repeats the model declaration
  ([`3a44f3b`](https://github.com/marcinpsk/netbox-nso-plugin/commit/3a44f3bed79716a558a804658ced76aabc79b64e))

- **apply**: Fail loudly when the shared Apply helper meets a refused preview
  ([`05d68bc`](https://github.com/marcinpsk/netbox-nso-plugin/commit/05d68bc08b61b631ef6af079ed0e77721c80a8d9))

- **apply**: Keep a promoted answer without a chain and stall its settlement
  ([`afb2b9f`](https://github.com/marcinpsk/netbox-nso-plugin/commit/afb2b9f3de499cc1d7966cca9957daa2b6918d84))

- **apply**: Keep an unexpired preview and an open automatic attempt in the retention check
  ([`a0474a5`](https://github.com/marcinpsk/netbox-nso-plugin/commit/a0474a5cf161f03074dc76460b62e7c7406c5d29))

- **apply**: Make the Apply preview UI tests exercise what they name
  ([`d1e1ebb`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d1e1ebb480875511d1792cc8c7d39d28c62a4fef))

- **apply**: Prove that a non-ready preview cannot confirm
  ([`94bdab7`](https://github.com/marcinpsk/netbox-nso-plugin/commit/94bdab72eff4d0fe35d9a10703f6b93fdbdfb98c))

- **apply**: Restore the raised transport case for a preparation push
  ([`25660fc`](https://github.com/marcinpsk/netbox-nso-plugin/commit/25660fcd2016fc9fc28642e2a9058cc6f3c8c5e2))

- **apply**: Return a refused preview from the shared Apply helper
  ([`ba409d2`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ba409d22a8bc5ba3b83fd1ae214b4d6b911e6ee5))

- **ci**: Check only the commands a workflow runs for OpenGrep
  ([`91a4bde`](https://github.com/marcinpsk/netbox-nso-plugin/commit/91a4bdefb3609be739590888d1270fcfa0057b46))

- **ci**: Pin the joined lane to the adapter 204 dry-run fix
  ([`aab5434`](https://github.com/marcinpsk/netbox-nso-plugin/commit/aab54342421080a9a7164b939505b17dbaad1a3e))

- **ci**: Pin the joined lane to the adapter review fixes
  ([`241dee5`](https://github.com/marcinpsk/netbox-nso-plugin/commit/241dee5817d685ac90c7834a6ca0043ab7f9232d))

- **refusal**: Check that a new preflight cause replaces the old one
  ([`3a53687`](https://github.com/marcinpsk/netbox-nso-plugin/commit/3a536876cd69a95c0149d222008177acd1117622))

- **route-policy**: Count the dependency locks the promotion takes
  ([`44cde7a`](https://github.com/marcinpsk/netbox-nso-plugin/commit/44cde7a802221aa70ffe419b76d45d5bd327213d))

- **settlement**: Replace snapshot checks that pass without snapshots
  ([`5670ffd`](https://github.com/marcinpsk/netbox-nso-plugin/commit/5670ffde5582b4abc337d8fa03df46d7e638f929))

- **settlement**: Stop the 40 ms stall on each test-double HTTP response
  ([`bb98da4`](https://github.com/marcinpsk/netbox-nso-plugin/commit/bb98da414532abf58b9efaca61c5835d9e39873f))


## v1.17.0 (2026-11-03)


## v1.16.0 (2026-11-03)

### Bug Fixes

- Drop acknowledged obligations before readiness raises evidence errors
  ([`a347f07`](https://github.com/marcinpsk/netbox-nso-plugin/commit/a347f07df9a06226c918453591d71410e9a0fa48))

- **display**: Read only the fence under an owner's current management
  ([`de74782`](https://github.com/marcinpsk/netbox-nso-plugin/commit/de74782b38cb93a15cf057f89e451b930c110adb))

- **opengrep**: Exempt only the bound listing from the truncation rule
  ([`22607b7`](https://github.com/marcinpsk/netbox-nso-plugin/commit/22607b779150bfb5016ae8ffda2b3138dcb10e21))

- **opengrep**: Match generator filters and require a raising truncation check
  ([`04fa870`](https://github.com/marcinpsk/netbox-nso-plugin/commit/04fa87057bf00350c44379bbae8e34b24b3b60ab))

- **probe**: Block registration when the probe generation was released
  ([`87b0d5f`](https://github.com/marcinpsk/netbox-nso-plugin/commit/87b0d5f6ecb953116bca825a53188b674ff5bd66))

- **probe**: Release an acknowledged deployment-evidence head
  ([`45d148d`](https://github.com/marcinpsk/netbox-nso-plugin/commit/45d148d31cee320c4d0377f155471a01540e627b))

- **refusal-display**: Bound ownerless execution summaries to the cursor store
  ([`4bbf97b`](https://github.com/marcinpsk/netbox-nso-plugin/commit/4bbf97bae50ea34badec8ee16771af7d162c7729))

- **settlement**: Bind a cadence-held obligation to its execution's attempt
  ([`8432f06`](https://github.com/marcinpsk/netbox-nso-plugin/commit/8432f06feb97456bb87e43f3cf25ed15d8f292fb))

- **settlement**: Keep a truncated generation listing blocking after an acknowledgement
  ([`7126a55`](https://github.com/marcinpsk/netbox-nso-plugin/commit/7126a555ea2dfd472d9ae6e7235962b4a6944d87))

- **settlement**: Persist the cleared stall record after an epoch reset
  ([`3834ce1`](https://github.com/marcinpsk/netbox-nso-plugin/commit/3834ce1c40905621db7acaca9c6be48157e8a016))

- **settlement**: Refresh the request fence after the walk persists its cursor
  ([`ff809c8`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ff809c8440c40e6b098f7eef44cd0cd333374ed7))

- **settlement**: Scope receipt invariants to their carrier and release acknowledged listing rows
  ([`3ef1408`](https://github.com/marcinpsk/netbox-nso-plugin/commit/3ef1408e90ff1d41284249f9e3dc6ffda6c2d16a))

- **settlement**: Stall on a truncated generation listing before any carrier commits
  ([`42d8027`](https://github.com/marcinpsk/netbox-nso-plugin/commit/42d8027fd6e5b704dd5056befa10d6188292e98e))

- **settlement**: Take the obligation attempt from the exact execution identity
  ([`98743b8`](https://github.com/marcinpsk/netbox-nso-plugin/commit/98743b8b0f4b2157c586ea5bb7fc9243482f719b))

- **views**: Reject a truncated generation listing before the jobs poll filters it
  ([`0f7e9c8`](https://github.com/marcinpsk/netbox-nso-plugin/commit/0f7e9c84e150ea4fddc49ac0fa9242006ff32b47))

### Chores

- **deps**: Bump filelock from 3.29.0 to 4.2.1
  ([`27aa2b0`](https://github.com/marcinpsk/netbox-nso-plugin/commit/27aa2b016b44db1ab3186c8eb750ddd0cf8414d1))

- **deps**: Bump undici from 8.12.1 to 8.12.3
  ([`1e035f6`](https://github.com/marcinpsk/netbox-nso-plugin/commit/1e035f6ee507d6867e34c510737c7d158a9d9fd6))

- **deps**: Bump virtualenv from 21.14.9 to 21.14.13
  ([`6f157fa`](https://github.com/marcinpsk/netbox-nso-plugin/commit/6f157fa2b7087287d55afe45dcd94d9f2c2c6162))

- **opengrep**: Accept the bare raise_evidence_errors call in the truncation exemption
  ([`2ce082d`](https://github.com/marcinpsk/netbox-nso-plugin/commit/2ce082dfda3f681ebea170656bce5f1b25fb659a))

- **opengrep**: Cover qualified fence lookups and projected listing filters
  ([`d733dfa`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d733dfaa2a25c1ff82109366227c737bb86ab8a6))

### Continuous Integration

- **test**: Pin the joined adapter at the refusal-contract commit
  ([`c6280fd`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c6280fd764868247265f39c59f576eaf52f9d69e))

### Testing

- Drain unexpected adapter double request bodies as raw bytes
  ([`3eee1af`](https://github.com/marcinpsk/netbox-nso-plugin/commit/3eee1affa7d35608e6ef465ef7a27d3f07408ac6))

- Readiness skips evidence errors of acknowledged obligations
  ([`d30a382`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d30a3825649a7009e93667edfd2769071a2ad110))

- Settlement adapter double answers a non-JSON unexpected request
  ([`6244aed`](https://github.com/marcinpsk/netbox-nso-plugin/commit/6244aed6131a88660eb64abd71264416cce2d103))

- **display**: Project an uncatalogued attributed cause as invalid evidence
  ([`37b9174`](https://github.com/marcinpsk/netbox-nso-plugin/commit/37b9174152e635aa21971fab5d0bcbd9de007645))

- **jobs**: Keep view exceptions for polls that expect success
  ([`2e914e9`](https://github.com/marcinpsk/netbox-nso-plugin/commit/2e914e9f0846026b7d434011d78a790d033f16fd))

- **opengrep**: Accept isinstance as a builtin rule root
  ([`48c44ac`](https://github.com/marcinpsk/netbox-nso-plugin/commit/48c44ac41b626b1988df9bbe46ff7e3406cc10c1))

- **refusal-display**: Check both rollback phrases in the negative summary cases
  ([`d706244`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d7062443e680e7a5f1a3a65d1d46339607545627))

- **settlement**: A truncated generation listing stalls before an earlier carrier commits
  ([`229efd4`](https://github.com/marcinpsk/netbox-nso-plugin/commit/229efd4b55bc5785f5b8fff9ee6c907eeaae9d8c))

- **settlement**: Acknowledged obligations never release a truncated generation listing
  ([`7c85567`](https://github.com/marcinpsk/netbox-nso-plugin/commit/7c85567a148c1913652adce74200d420de64b38e))

- **settlement**: Prove the obligation attempt comes from the exact execution identity
  ([`6f07076`](https://github.com/marcinpsk/netbox-nso-plugin/commit/6f070762a187731e0c12870b8cdecdc88ac5bf5c))


## v1.15.0 (2026-10-28)

### Testing

- **observation**: Isolate the invalid name and index document cases
  ([`1f26c65`](https://github.com/marcinpsk/netbox-nso-plugin/commit/1f26c655e14aef1ea35a90e67ca0fa69cefd92fe))


## v1.14.0 (2026-10-27)

### Bug Fixes

- **authz**: Install the SQL backstop on every database alias
  ([`bc2c395`](https://github.com/marcinpsk/netbox-nso-plugin/commit/bc2c3957f8ffcd2e8901ec10bf3b1fc3e77f0ace))

- **authz**: Latch an add denial on every enclosing scope
  ([`25c3a1a`](https://github.com/marcinpsk/netbox-nso-plugin/commit/25c3a1a641ca7e0949e8fe376f07531598340d57))

- **authz**: Roll back operator writes when a view answers an exception
  ([`c3921fa`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c3921fa65fa65257e385f7411d2bc050e9ebdd7a))

- **bfd**: Settle an owned row only when the native row matches the intent
  ([`85caf73`](https://github.com/marcinpsk/netbox-nso-plugin/commit/85caf731603d78faf6f734b407ae73973f9f26d2))

- **jobs**: Serve a polled job that is older than the listing page
  ([`08e1241`](https://github.com/marcinpsk/netbox-nso-plugin/commit/08e1241517b066fa29e60a5b8111039774e09681))

### Chores

- **ci**: Bump the actions group with 3 updates
  ([`37e5803`](https://github.com/marcinpsk/netbox-nso-plugin/commit/37e5803166d0343f1096a9abe463aad43ee0683d))

- **deps**: Bump the python-minor-patch group with 2 updates
  ([`d5d2406`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d5d240637b8da1495f9c622a8a8ae892e585ed28))

- **deps**: Bump vitest from 5.0.4 to 5.0.5 in the js-minor-patch group
  ([`73c7241`](https://github.com/marcinpsk/netbox-nso-plugin/commit/73c72417b3f0b7bd9b3a9e30510861eea3831617))

- **reuse**: Give the new authorization tests the full copyright line
  ([`284df1c`](https://github.com/marcinpsk/netbox-nso-plugin/commit/284df1cbffc24288c81a131019f73c25eadedfb1))

### Refactoring

- **authz**: Resolve an onboarding instance selection in one helper
  ([`3663f6b`](https://github.com/marcinpsk/netbox-nso-plugin/commit/3663f6b511883eae5187d8f4e4114a713592d652))

### Testing

- **ipam**: A shared-operation conflict in bulk auto-assign writes nothing
  ([`007c2a3`](https://github.com/marcinpsk/netbox-nso-plugin/commit/007c2a349506f10aaa5324d9f644e57d788be0d5))

- **jobs**: Prove the unknown polled job reaches the adapter lookup
  ([`e0c534d`](https://github.com/marcinpsk/netbox-nso-plugin/commit/e0c534d9bf75a5ffe6c8ececcfef1fbf1322fc46))

- **vlan**: Commit the competing rescope attachment on its own connection
  ([`bf1b646`](https://github.com/marcinpsk/netbox-nso-plugin/commit/bf1b6466d7604b6ce035bed343f3372edfc09060))


## v1.13.0 (2026-10-25)

### Bug Fixes

- **settlement**: Read null admission generations as empty links
  ([`50b564a`](https://github.com/marcinpsk/netbox-nso-plugin/commit/50b564a6d2ae6b0a484f070f5061daca74b4387b))

- **settlement**: Report a null evidence response as an invalid stored response
  ([`fcd4b5d`](https://github.com/marcinpsk/netbox-nso-plugin/commit/fcd4b5d853df2c559696980890aea0dad2a84ad8))

- **settlement**: Validate replay responses before reconciliation
  ([`2b770b9`](https://github.com/marcinpsk/netbox-nso-plugin/commit/2b770b96e1c7d5fe5d36d3d2fa20b1fea7a2b4f6))

### Chores

- **opengrep**: Match repr() assertions that carry a failure message
  ([`96bcafb`](https://github.com/marcinpsk/netbox-nso-plugin/commit/96bcafbd467fa930e7c6a4158c50a2da80d5dd75))

### Continuous Integration

- Pin the joined adapter to the refusal catalog contract
  ([`13cbc31`](https://github.com/marcinpsk/netbox-nso-plugin/commit/13cbc3117b2c6b03a7c5b9bf8cec2c5bdb349bc6))

### Testing

- **refusal**: Bind each corpus message to its corpus records
  ([`7d88f69`](https://github.com/marcinpsk/netbox-nso-plugin/commit/7d88f6933a0db924f05a409b4008dfafc68b3021))


## v1.12.0 (2026-10-23)

### Bug Fixes

- **api**: Return a fixed detail when the sync-complete callback is deferred
  ([`06363f0`](https://github.com/marcinpsk/netbox-nso-plugin/commit/06363f07d3bee4e22a00c48c1455b1d7534218f8))

- **deployment-gate**: Parse probe UUID options with argparse
  ([`0a4a5b5`](https://github.com/marcinpsk/netbox-nso-plugin/commit/0a4a5b51a652360c37f8353d88666bc8997c2431))

- **probe**: Report a changed BGP owner footprint as a blocked probe
  ([`ddcae52`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ddcae5235913b139b301aab2502a70ed1dfbe3e7))

- **refusal-display**: Read the current-epoch fence in row_projection
  ([`54c6486`](https://github.com/marcinpsk/netbox-nso-plugin/commit/54c64862214cbaef728e44c4b5c1f3db240daf88))

- **retention**: Print a prune cursor that --after can act on
  ([`3d657cc`](https://github.com/marcinpsk/netbox-nso-plugin/commit/3d657cc3ac7b18d9269052266aaae95910d7279f))

### Chores

- **deps**: Bump certifi from 2026.5.20 to 2026.10.19
  ([`ade5d17`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ade5d177ad34e6b0744d913d6b20326b316abce7))

- **deps**: Bump virtualenv from 21.7.13 to 21.14.9
  ([`0b6b69a`](https://github.com/marcinpsk/netbox-nso-plugin/commit/0b6b69a9fee6c85ca95aa3fb1297618d72518a57))

### Performance Improvements

- **apply-preview**: Load the relations the owner formatters read
  ([`29f0e8d`](https://github.com/marcinpsk/netbox-nso-plugin/commit/29f0e8dd415221bc9bbe1dc3e3c58de6933f354e))

- **interface-state**: Project only unsettled interface owners in the attention list and state
  filter
  ([`1cb8e63`](https://github.com/marcinpsk/netbox-nso-plugin/commit/1cb8e631ed35988a68ad99dc8d6c2ab823e8c233))

- **interface-state**: Project the rendered list page once
  ([`5c8f5fb`](https://github.com/marcinpsk/netbox-nso-plugin/commit/5c8f5fbfa7e25b019ce8910af7709e806ab97817))

### Testing

- **probe**: Pin owner fencing by the bounded probe read
  ([`014a226`](https://github.com/marcinpsk/netbox-nso-plugin/commit/014a226dc43d7a9f41b94a125acb676a95303980))

- **settlement**: Use the adapter generation shape for carrierless stalls
  ([`c608058`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c60805858324ba5c6d6b7ad39fd0b7b923af3190))


## v1.11.0 (2026-10-22)

### Bug Fixes

- Address structured settlement review findings
  ([`4f208d0`](https://github.com/marcinpsk/netbox-nso-plugin/commit/4f208d0ef2f54e86b13fa5d9e506b2253e3985fa))

- Recover execution order before retry settlement
  ([`d67582c`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d67582cc67da7d7180b6aeccf97a6e70e45b8fa1))

- **capture**: Restore a rejected manual attempt after an observation-only fence advance
  ([`c94acaa`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c94acaa453629e366f301ebbdbf750fbb85d94e5))

- **ci**: Allocate the live contract database port
  ([`9e9a764`](https://github.com/marcinpsk/netbox-nso-plugin/commit/9e9a764bde04530d52161981395633b4a64b7fc1))

- **journal**: Journal every route-policy carrier of one feed page
  ([`2d52db1`](https://github.com/marcinpsk/netbox-nso-plugin/commit/2d52db14a17245f8eaa967e97db531cc41cf8cbb))

- **reconcile**: Check the route-policy journal store against the settlement cursor
  ([`f369d1b`](https://github.com/marcinpsk/netbox-nso-plugin/commit/f369d1b235b3a95fe51b3f240ca7b7576089c904))

- **settlement**: Advance the cursor over history from an earlier mapping epoch
  ([`c675686`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c6756862a01ebb10934769b40dc1e8ddf606efe6))

- **settlement**: Drain the feed when its backlog exceeds the evidence bound
  ([`8f239d0`](https://github.com/marcinpsk/netbox-nso-plugin/commit/8f239d0ba09a1dec514f0f2172207f612758e821))

- **settlement**: Keep consumed history across a source-epoch change
  ([`36d4ce1`](https://github.com/marcinpsk/netbox-nso-plugin/commit/36d4ce15d7efa8b4c9f3e944d56bd29a5208bba6))

- **settlement**: Keep per-device failure isolation in the sweep
  ([`d6a0049`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d6a00496e6b217980ce1d9fc2c6971b6f3357d98))

- **settlement**: Read a null admission generation list as empty
  ([`a5644f7`](https://github.com/marcinpsk/netbox-nso-plugin/commit/a5644f714a979642640674ed7c4cd13a76ea2357))

- **settlement**: Read a replaced carrier's certificate under the cursor epoch
  ([`b11f814`](https://github.com/marcinpsk/netbox-nso-plugin/commit/b11f814b1bcb534200b478b32196312e4bc346a6))

- **settlement**: Record a rejected batch invariant once per generation
  ([`6598869`](https://github.com/marcinpsk/netbox-nso-plugin/commit/6598869800d750b5ea3dd68bb51186f5dca4449b))

- **settlement**: Skip abandoned generations that never had a carrier job
  ([`1f63541`](https://github.com/marcinpsk/netbox-nso-plugin/commit/1f63541558866557e0b6c38225bdd37a3de724d8))

- **settlement**: Stall on an evidence invariant from the feed walk
  ([`eaf4030`](https://github.com/marcinpsk/netbox-nso-plugin/commit/eaf4030c9323e7515ba3c2d65b217b0a75f84da3))

- **views**: Add outcome counts to the Apply-chain jobs
  ([`3b60500`](https://github.com/marcinpsk/netbox-nso-plugin/commit/3b605007ec4fb34157bb315256c9065b56729489))

### Chores

- **ci**: Bump astral-sh/setup-uv
  ([`781e3aa`](https://github.com/marcinpsk/netbox-nso-plugin/commit/781e3aad47a709955fe34748c6409555328a332f))

- **deps**: Bump the js-minor-patch group with 2 updates
  ([`ae6cfc1`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ae6cfc1961f070a864fec027f3d82ab4d82aab26))

- **deps**: Bump the python-minor-patch group with 3 updates
  ([`45c35a1`](https://github.com/marcinpsk/netbox-nso-plugin/commit/45c35a195c1a68e949d914326534c4bc0abddb80))

- **opengrep**: Flag per-row mirror_refresh loops outside a batch footprint
  ([`96205b9`](https://github.com/marcinpsk/netbox-nso-plugin/commit/96205b97f1600f2059a9dd499637042916ee8f4c))

- **opengrep**: Refuse a test call that borrows another test class's method
  ([`a5f51ba`](https://github.com/marcinpsk/netbox-nso-plugin/commit/a5f51ba941315301c2611d6dfc70a1ac042fbe2f))

### Continuous Integration

- Pin the uv version of the joined-pin job
  ([`9fc5d78`](https://github.com/marcinpsk/netbox-nso-plugin/commit/9fc5d78635ea52fa15f21478776260d36aa6a77e))

- **test**: Record two renamed tests under their current names
  ([`95c9bae`](https://github.com/marcinpsk/netbox-nso-plugin/commit/95c9baec2dcf076d177884d172fc6626cb032ee4))

### Features

- Settle structured deployment outcomes
  ([`58f6eae`](https://github.com/marcinpsk/netbox-nso-plugin/commit/58f6eae84f24769feb55cded9111dcdf3ef7cf8e))

### Performance Improvements

- **fence**: Load observation owners with one query per model
  ([`83cfdfa`](https://github.com/marcinpsk/netbox-nso-plugin/commit/83cfdfadf36a6ea1ab5e88c5a3415c028e3df9df))

- **fence**: Read sibling owners with one query per overlay model
  ([`1609996`](https://github.com/marcinpsk/netbox-nso-plugin/commit/1609996b9285cf7b3119917048d1f52f069f8b50))

- **signals**: Batch per-row lifecycle saves of one adapter response
  ([`4cf6af4`](https://github.com/marcinpsk/netbox-nso-plugin/commit/4cf6af431b6db594b4b5d31b566cb048b976785e))

- **writer**: Load planned overlay saves with one query per model
  ([`c6dcb0f`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c6dcb0f6f8a238f51e2ae82b476989e38b3a4bff))

### Testing

- Align job and locking fixtures with current contracts
  ([`1765651`](https://github.com/marcinpsk/netbox-nso-plugin/commit/176565180cd08b56d8b965403a3f126a347fd7e6))

- Align test names and fixtures with the shared contracts
  ([`90f897c`](https://github.com/marcinpsk/netbox-nso-plugin/commit/90f897c6e5d08195a7a01f829b6879ee4eb3e408))

- Share the lifecycle fence helpers through a mixin
  ([`d34b26d`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d34b26d159898c9ff691e64718deb535c71cb881))

- **ci**: Find the joined-pin job by its workflow checkout path
  ([`0c0e090`](https://github.com/marcinpsk/netbox-nso-plugin/commit/0c0e0906fa4c80138924fcbfb67ec36d70260861))

- **client**: Refuse a job count map without structured evidence
  ([`256df2e`](https://github.com/marcinpsk/netbox-nso-plugin/commit/256df2e8900b8e0608edc36849bd1aa9e8a4210b))

- **contract**: Read the generation enum from the live adapter checkout
  ([`b0d8040`](https://github.com/marcinpsk/netbox-nso-plugin/commit/b0d8040e4535b6d9dd0b48b01cccea26b84ff34b))

- **ownership**: Assert the exact overlay SELECT count per planned row
  ([`c6f9be5`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c6f9be54da4da6d8f1d811c1f43add83a9b71d3f))

- **reconcile**: Journal the route-policy carrier through run_device_reconcile
  ([`f321586`](https://github.com/marcinpsk/netbox-nso-plugin/commit/f321586df606784bde54860cc91d08a16a8fb0a2))

- **settlement**: Derive fixture sections from the production registry
  ([`5fca938`](https://github.com/marcinpsk/netbox-nso-plugin/commit/5fca938ee9e47a45b0ea6a556ac8a66ee246a6e6))

- **settlement**: Prove the sweep polls a bound selection
  ([`0919e2e`](https://github.com/marcinpsk/netbox-nso-plugin/commit/0919e2e08cb408093e561b622f4e6ff20aa00241))

- **settlement**: Share BGP settlement helpers through a mixin
  ([`db6deef`](https://github.com/marcinpsk/netbox-nso-plugin/commit/db6deef64648fdb072b94a68e280f8e80b222cca))

- **writer**: Assert the preserved apply-attempt id on a content save
  ([`7ccb3db`](https://github.com/marcinpsk/netbox-nso-plugin/commit/7ccb3db8986efda7c878e026cdd5dd9edf69b096))


## v1.10.0 (2026-10-18)

### Bug Fixes

- **apply**: Redact emitted secrets in capture bookkeeping
  ([`db20b47`](https://github.com/marcinpsk/netbox-nso-plugin/commit/db20b47772d574e5f82cbc2b0d4df8547bb42bdc))

- **apply**: Report a mid-preparation epoch change as changed intent
  ([`e217743`](https://github.com/marcinpsk/netbox-nso-plugin/commit/e217743e12ca61cd6bb0c7d7d46378ca600f1cb5))

- **apply**: Restore manual bookkeeping after read progress
  ([`aa1fb0d`](https://github.com/marcinpsk/netbox-nso-plugin/commit/aa1fb0d837ebe074bc500bbe73b3dda9e2192896))

- **bgp**: Align owned peer overlays on device mirrors
  ([`760ef28`](https://github.com/marcinpsk/netbox-nso-plugin/commit/760ef28089c40274fe326b871dd665b07fc98d71))

- **bgp**: Create no native router on a conflicted read
  ([`5f12dc6`](https://github.com/marcinpsk/netbox-nso-plugin/commit/5f12dc6ff88795a5a5f319abae1cd6778edef797))

- **bgp**: Keep owned peer intent when a read recreates the native peer
  ([`23f1702`](https://github.com/marcinpsk/netbox-nso-plugin/commit/23f1702e520d99f36d3a10a9f36a09c76fa3f873))

- **bgp**: Keep pending owned peer intent through a device mirror
  ([`3a2235a`](https://github.com/marcinpsk/netbox-nso-plugin/commit/3a2235ad13b5de051742bdde9fc0e5014a376c69))

- **bgp**: Keep the operator message and state id in the peer push blocker
  ([`7b996a8`](https://github.com/marcinpsk/netbox-nso-plugin/commit/7b996a89a383ac1c41d637cefc13f92ccc910807))

- **bgp**: Make router Accept yield accepted
  ([`5ff7d8a`](https://github.com/marcinpsk/netbox-nso-plugin/commit/5ff7d8afcdfec686ed8a2ed9f54220c628f7c618))

- **bgp**: Merge duplicate peer observations for display
  ([`1e3accc`](https://github.com/marcinpsk/netbox-nso-plugin/commit/1e3accce9708812838a694b47aed863ea902c46d))

- **bgp**: Offer peer bulk accept only for unowned peers
  ([`56d57a3`](https://github.com/marcinpsk/netbox-nso-plugin/commit/56d57a3cf5b01abdf57bf66953508fb41cad8987))

- **bgp**: Preserve native owned peer intent across reads
  ([`a612291`](https://github.com/marcinpsk/netbox-nso-plugin/commit/a6122917ed9803b6c740884a4ea3fc9da3abbfe0))

- **bgp**: Preserve owned peer intent on reads
  ([`b601caf`](https://github.com/marcinpsk/netbox-nso-plugin/commit/b601caffc3119d0537650b29c925d8e4c5bb40f8))

- **bgp**: Read a NetBox-side scope or AF removal on an unowned router as changed
  ([`6cfa916`](https://github.com/marcinpsk/netbox-nso-plugin/commit/6cfa9165513a918b268ee32a13f571040edd2d1f))

- **bgp**: Repend owned routers on device drift and absence
  ([`e35dc87`](https://github.com/marcinpsk/netbox-nso-plugin/commit/e35dc87d42333f5d2eb0401577abc583e8d3e8f7))

- **bgp**: Report NetBox drift on an unowned router as changed
  ([`6e98add`](https://github.com/marcinpsk/netbox-nso-plugin/commit/6e98add17b238bc124e59a21a0c3056e5608cfa0))

- **bgp**: Require native identity agreement before settlement
  ([`1393c36`](https://github.com/marcinpsk/netbox-nso-plugin/commit/1393c36f16343e127e93f0ebed7b5913c5001918))

- **bgp**: Require native permissions for inline peer edits
  ([`28b8ac0`](https://github.com/marcinpsk/netbox-nso-plugin/commit/28b8ac04d45285fb12ce1499ab84561f975ff398))

- **bgp**: Require owned peer intent for read settlement
  ([`946ac88`](https://github.com/marcinpsk/netbox-nso-plugin/commit/946ac885310ab1a58d2167fcfb05326d87662211))

- **bgp**: Resolve device references before peer merge
  ([`ed1042f`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ed1042f5c88ee88ce13ed239c2886201eb9db85b))

- **bgp**: Reuse retained peer state on peer creation
  ([`2bdfc0b`](https://github.com/marcinpsk/netbox-nso-plugin/commit/2bdfc0bd210ecbc95f72cf5c821533723c4809f5))

- **bgp**: Reuse retained router state on peer creation
  ([`cce5759`](https://github.com/marcinpsk/netbox-nso-plugin/commit/cce5759a92400e786a27dd812bd287f0a1f41917))

- **bgp**: Settle review findings on the router overlay
  ([`50c9a12`](https://github.com/marcinpsk/netbox-nso-plugin/commit/50c9a12a75fe818c1d45cec4472ab245ba10cc51))

- **bgp**: Share peer qualification for rendering and settlement
  ([`88835cc`](https://github.com/marcinpsk/netbox-nso-plugin/commit/88835cc2c753ceba54a1652334522cfde83f8b42))

- **bgp**: Show operators only authored BGP intent reasons
  ([`3a608af`](https://github.com/marcinpsk/netbox-nso-plugin/commit/3a608af1800cfb85aa1ef2ab37f1daf29ec9bb83))

- **bgp**: Track device bfd_enabled in the peer read merge
  ([`31b73b8`](https://github.com/marcinpsk/netbox-nso-plugin/commit/31b73b8f80c35f1df9a9e451ae93af8ffc3890a4))

- **bgp**: Validate inline peer edits against permission constraints
  ([`41a428d`](https://github.com/marcinpsk/netbox-nso-plugin/commit/41a428da272057029c02e17972f41086752a8fa5))

- **bgp**: Validate inline router edits against permission constraints
  ([`4c5e760`](https://github.com/marcinpsk/netbox-nso-plugin/commit/4c5e760fbb4cb664ad4b4183fa3ba81f971a9acf))

- **drain**: Commit a takeover abandon before the claim re-forms
  ([`d782cf7`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d782cf7a4d29ee303418dfb12b706f78f42e07bc))

- **drain**: Handle capture source epoch changes
  ([`f4ac4f6`](https://github.com/marcinpsk/netbox-nso-plugin/commit/f4ac4f62470f415e599371d11c996ae790d73555))

- **intent**: Keep unsaved BGP graph rows off orphaned owned overlays
  ([`ca19fa7`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ca19fa701aa37b444c7526feda52aaa2f2cc5799))

- **ownership**: Clear the Apply attempt when an operator edit repends a row
  ([`998adf6`](https://github.com/marcinpsk/netbox-nso-plugin/commit/998adf6fdac3647ef25a9df840e3740303a8fa6d))

- **permissions**: Restrict device apply previews
  ([`13b6899`](https://github.com/marcinpsk/netbox-nso-plugin/commit/13b68997e51dc331a17d29b3c3b4fd178b22b9ac))

- **read-gate**: Validate the observation before the family planner runs
  ([`72ae179`](https://github.com/marcinpsk/netbox-nso-plugin/commit/72ae1790a3cf12e33a335488e7a2bfae7cd120dc))

- **redistribution**: Reject a malformed BGP destination shape at the read
  ([`97c496c`](https://github.com/marcinpsk/netbox-nso-plugin/commit/97c496c8c4325f6b83bd88ba8ef1c2b66a7c66cc))

- **redistribution**: Store a BGP destination reference with a canonical ASN
  ([`e5df5de`](https://github.com/marcinpsk/netbox-nso-plugin/commit/e5df5de2aa73ec2306544ad01e43288792f44efb))

- **refusal**: Enforce unbound selection uniqueness without NULLS NOT DISTINCT
  ([`86ed5f7`](https://github.com/marcinpsk/netbox-nso-plugin/commit/86ed5f73727bc6c98f108fd2d15a1ad8b5c89334))

- **refusal**: Reject succeeded carriers without results
  ([`a6b3a23`](https://github.com/marcinpsk/netbox-nso-plugin/commit/a6b3a2344c05e5b1ae86c8034420d1bb6b75ae00))

- **review**: Preserve owner conflicts and batch manifest relations
  ([`f79bd59`](https://github.com/marcinpsk/netbox-nso-plugin/commit/f79bd59d9a7027e823e55bb9eab854fe879e522d))

- **review**: Qualify BGP observations and retain failed deliveries
  ([`d01ff43`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d01ff434cb27b86aa030ee6d9b2680ec6473fc24))

- **settlement**: Release superseded rows of an attempt that was not promoted
  ([`9242217`](https://github.com/marcinpsk/netbox-nso-plugin/commit/9242217e3d80bd698b784523e056b8427356ad5c))

- **signals**: Report a missing native BGP peer as an unsent local block
  ([`f9a2fc1`](https://github.com/marcinpsk/netbox-nso-plugin/commit/f9a2fc15e18f09826017d2ea9b45d5144b960886))

- **status**: Never settle an owned row on a reconcile conflict
  ([`c248956`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c248956eb92e138557c04d8fd1d2af73e15263c5))

### Chores

- Move the docs and workflow changes to their own PR to main
  ([`a0cbf31`](https://github.com/marcinpsk/netbox-nso-plugin/commit/a0cbf31e9927f085dfbd40cb7a05dae02d1a2f7e))

- **ci**: Bump the actions group with 3 updates
  ([`60eaa0a`](https://github.com/marcinpsk/netbox-nso-plugin/commit/60eaa0a103c7607d3ae6c1e4ee87959b954ffbd7))

- **deps**: Bump jsdom
  ([`7d9c67f`](https://github.com/marcinpsk/netbox-nso-plugin/commit/7d9c67fb1cf3729513e1d1b776d5ebd8b2cf1970))

- **deps**: Bump the python-minor-patch group with 2 updates
  ([`cf1491e`](https://github.com/marcinpsk/netbox-nso-plugin/commit/cf1491ee2132f5c16038aebbd9513a28341f56c0))

- **opengrep**: Reject caught exception text at operator message sinks
  ([`a98bfc2`](https://github.com/marcinpsk/netbox-nso-plugin/commit/a98bfc2c7c333e03546c9cca494c132f8174e372))

### Continuous Integration

- **contract**: Pin the refusal settlement fixture and add the BGP peer intent design
  ([`5989899`](https://github.com/marcinpsk/netbox-nso-plugin/commit/5989899d2cc9f58989be9d0e086ffa6b25e17141))

### Documentation

- **bgp**: Record native peer intent ownership design
  ([`e793d3e`](https://github.com/marcinpsk/netbox-nso-plugin/commit/e793d3eeb4318dde9243848d96e8115ffe3241d1))

- **tests**: Drop the stale CI runner claim from IntentPushResetMixin
  ([`d52b036`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d52b036e2e305069114c1c9978aabf9db8aa4989))

### Features

- **apply**: Capture durable selections and overlay snapshots before send
  ([`183da8f`](https://github.com/marcinpsk/netbox-nso-plugin/commit/183da8f3b685da64b5211df39fa5478117e4f50f))

- **bgp**: Add NSOBGPRouterState overlay that owns the bgp.router outcome
  ([`b25614d`](https://github.com/marcinpsk/netbox-nso-plugin/commit/b25614d979cf6e56f48bd8d2669a862e13a8de22))

- **bgp**: Edit and display native peer intent
  ([`060655f`](https://github.com/marcinpsk/netbox-nso-plugin/commit/060655fdd2fd66a61d32671cbdfc93e612736164))

- **refusal**: Add the refusal settlement ledger, registry and contract
  ([`8024646`](https://github.com/marcinpsk/netbox-nso-plugin/commit/80246468f5784e9f72aeaee2031977f6d1605d4b))

### Performance Improvements

- **bgp**: Qualify router identity with one query
  ([`d279ee7`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d279ee7a57ae40e84a19ef0752575b7dc23bae90))

- **preview**: Read the published BGP peer index once per Apply preview
  ([`6b395dc`](https://github.com/marcinpsk/netbox-nso-plugin/commit/6b395dc8f93fb5134788dbd74dfb653ce67a36a0))

### Refactoring

- **apply**: Move Apply admission checks out of views
  ([`a0af5c3`](https://github.com/marcinpsk/netbox-nso-plugin/commit/a0af5c34273de9026766615c85f98685048ac0bf))

- **bgp**: Remove overlay peer value storage
  ([`468cb65`](https://github.com/marcinpsk/netbox-nso-plugin/commit/468cb6521a447cd875926cda70aec4761a38d580))

- **bgp**: Share canonical native peer wire content
  ([`ad5f7f8`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ad5f7f835784ca38f0464a335eb71b362345b3bb))

- **migrations**: Squash 0034-0037 into one refusal settlement migration
  ([`9debef5`](https://github.com/marcinpsk/netbox-nso-plugin/commit/9debef5fad76d863ac9900b1608ae6630c7ff909))

### Testing

- **bgp**: Expect owned peers to keep native intent on device drift
  ([`c7b1788`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c7b17887bc57312ef4f1ed195e9a0f733ef18407))

- **bgp**: Name blocked unknown VRF behavior
  ([`fc87053`](https://github.com/marcinpsk/netbox-nso-plugin/commit/fc870537dd5cef31d2dcbf82680e24fc2c3f536d))

- **bgp**: Pin the retained router-state producer in peer creation
  ([`827489f`](https://github.com/marcinpsk/netbox-nso-plugin/commit/827489f6bf5a96829237cdf4f2b7c3be451f2f04))

- **migrations**: Accept later migrations after the router ledger chain
  ([`5b19175`](https://github.com/marcinpsk/netbox-nso-plugin/commit/5b19175b6d9decbbb2002799bf5daa7cc2fbe85c))

- **refusal**: Pin document-section names for split-section streams
  ([`e77bc54`](https://github.com/marcinpsk/netbox-nso-plugin/commit/e77bc542a131906a524e3aae7681e4879fe1d98c))

- **renderer**: Use canonical redistribution destinations
  ([`e8df15e`](https://github.com/marcinpsk/netbox-nso-plugin/commit/e8df15e771cd54e253a827dc94c2577ce3e74429))

- **review**: Align fixtures with explicit BGP destinations
  ([`2bd52bf`](https://github.com/marcinpsk/netbox-nso-plugin/commit/2bd52bfad90698d9720bdde9e9fabfc5c0e07798))


## v1.9.0 (2026-10-10)

### Bug Fixes

- **differences**: Key a redistribution destination VRF by its protocol
  ([`7133590`](https://github.com/marcinpsk/netbox-nso-plugin/commit/71335909cb9ad6985707681eb19fa10d165c3fa0))

- **differences**: Name the redistribute collection in a destination coverage gap
  ([`1579f26`](https://github.com/marcinpsk/netbox-nso-plugin/commit/1579f266df0f7687780012dc551e45ed7f1740e2))

- **sync**: Block a device prefix length that the address family cannot hold
  ([`5ca8590`](https://github.com/marcinpsk/netbox-nso-plugin/commit/5ca8590a0a138efcda1bd43043a7b2ffab720813))

- **sync**: Match a global-table address that the adapter reports with an empty VRF
  ([`341b03a`](https://github.com/marcinpsk/netbox-nso-plugin/commit/341b03a2780f38f94528ac637929ec65863ff6f0))

### Build System

- **deps**: Declare jsonschema as a range, not an exact pin
  ([`b5c7390`](https://github.com/marcinpsk/netbox-nso-plugin/commit/b5c7390e7a61138a2d971dcc3db16fb3f72c5a85))

### Chores

- **deps**: Bump source-map-js from 1.2.1 to 1.2.2
  ([`f9926df`](https://github.com/marcinpsk/netbox-nso-plugin/commit/f9926df7856de409454cee410f809871bb259ddf))

### Continuous Integration

- Test one lane, NetBox v4.7.2 on Python 3.14
  ([`28423ba`](https://github.com/marcinpsk/netbox-nso-plugin/commit/28423ba0c8ebf26c9743ec34927860c230a99096))

### Features

- **differences**: Compare routing scopes with device observations
  ([`0c3b4ef`](https://github.com/marcinpsk/netbox-nso-plugin/commit/0c3b4ef918357ad75d6dae0dcb99893bbc3719a1))

### Performance Improvements

- **differences**: Resolve the NED and route VRFs once per pass, not per route
  ([`54d9d4d`](https://github.com/marcinpsk/netbox-nso-plugin/commit/54d9d4dd32719fe98672cf78992a0ba9a947c2a7))

### Refactoring

- **differences**: Define the routing scope set once
  ([`88aabb5`](https://github.com/marcinpsk/netbox-nso-plugin/commit/88aabb56552f5b82f20c094387a30b7f516230ac))

### Testing

- **route-policy**: Build the fake observation from the captured payload
  ([`c2d7f63`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c2d7f631886f998b94a437e0fbf9e126fed34eb1))

- **views**: Name the plugin action and the adapter path in the refresh docstring
  ([`d85604b`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d85604bca56951964487dd5e13f1c71cea8eb411))


## v1.8.0 (2026-10-07)


## v1.7.1 (2026-10-05)

### Bug Fixes

- **lacp**: Keep owned bundle intent editable while the device omits it
  ([`5b5a3c2`](https://github.com/marcinpsk/netbox-nso-plugin/commit/5b5a3c20c0c634e4de404fe9d07dd8e3d94984f3))

- **ui**: Clear a blocked-removal preview when its orphan set changes
  ([`dab0985`](https://github.com/marcinpsk/netbox-nso-plugin/commit/dab09850c0c5d2839346fd60db41a2ee074e9320))

### Chores

- **deps**: Bump ruff
  ([`2842137`](https://github.com/marcinpsk/netbox-nso-plugin/commit/284213759cc1c4707787be44cd5534be4551978c))

- **deps**: Bump urllib3 from 2.7.0 to 2.8.0
  ([`d4f0cbb`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d4f0cbb2b1b516301c1f27a8b6c6b89b6ad75d40))

- **deps**: Bump virtualenv from 21.3.3 to 21.7.13
  ([`a4729d8`](https://github.com/marcinpsk/netbox-nso-plugin/commit/a4729d86bbb12fd7076e2e42576f911b50005e40))

- **deps**: Bump vitest from 5.0.1 to 5.0.3 in the js-minor-patch group
  ([`377325a`](https://github.com/marcinpsk/netbox-nso-plugin/commit/377325a943d35508ec0f778e08c7887be431fecb))

### Testing

- Stub the reconcile lease in the fault isolation tests
  ([`f05285a`](https://github.com/marcinpsk/netbox-nso-plugin/commit/f05285aa486e52cdb9f642c09ed5dcf7908f7abf))

- **ci**: Parse workflow triggers as YAML and validate coverage fixtures
  ([`bea5378`](https://github.com/marcinpsk/netbox-nso-plugin/commit/bea5378b0ba9afbc84b512509599943f0c542767))


## v1.7.0 (2026-10-02)

### Bug Fixes

- **ownership**: Lock only overlay rows during status updates
  ([`aa23892`](https://github.com/marcinpsk/netbox-nso-plugin/commit/aa238923218a50d8b6979d37b6ef2971a943372f))

### Features

- **ownership**: Start ownership only through a classified explicit grant
  ([`7a15b09`](https://github.com/marcinpsk/netbox-nso-plugin/commit/7a15b091fe8363afc13f83a8e9b71100371e761f))

### Testing

- **opengrep**: Serialize path labels for parallel workers
  ([`7342a8e`](https://github.com/marcinpsk/netbox-nso-plugin/commit/7342a8e465d0f44360d3bd890b5d83a160f4e72f))


## v1.6.2 (2026-10-01)

### Bug Fixes

- **ownership**: Never acquire a NetBox-only row without an operator action
  ([`ed7c5ba`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ed7c5baac8b661e758dcedef1763d02200cabbdf))

### Chores

- **opengrep**: Pin explicit ownership grants and forbid raw overlay DML
  ([`d667441`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d667441f94c8dce77bb97fdef5cfe2453e778d67))


## v1.6.1 (2026-09-30)

### Bug Fixes

- **opengrep**: Carry VLAN name provenance through any expression and nested scopes
  ([`1333f90`](https://github.com/marcinpsk/netbox-nso-plugin/commit/1333f90de399a9dad20fc63a4c559ee8b3f2154a))

- **opengrep**: Check one VLAN destination set for suffix and regex provenance
  ([`85f2f6a`](https://github.com/marcinpsk/netbox-nso-plugin/commit/85f2f6aae434bac65bb7851ba2f0f1c0169d531c))

- **opengrep**: Fail closed on every binding kind in the VLAN flow check
  ([`be0e5e0`](https://github.com/marcinpsk/netbox-nso-plugin/commit/be0e5e03cd24737976979668c1436faac8be1e8c))

- **opengrep**: Follow augmented assignments and complete if/else overwrites in the VLAN flow check
  ([`7921c58`](https://github.com/marcinpsk/netbox-nso-plugin/commit/7921c587438c31896fe5be1fefc82c4531dfba96))

- **opengrep**: Kill VLAN name provenance only on a dominating overwrite
  ([`cfd8956`](https://github.com/marcinpsk/netbox-nso-plugin/commit/cfd895678edda74f7beec6b43e47433672d3c254))

- **opengrep**: Match tuple-unpacked VLAN provenance element by element
  ([`c7eaa55`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c7eaa559a37bb7806e69520686d9d78310e457f5))

- **opengrep**: Memoize VLAN flow provenance and resolve defaults in the enclosing scope
  ([`1e5e341`](https://github.com/marcinpsk/netbox-nso-plugin/commit/1e5e341b19128329cc967176097f04550ddb9900))

- **opengrep**: Resolve VLAN flow names through nested defaults and comprehensions in any order
  ([`34f7ce2`](https://github.com/marcinpsk/netbox-nso-plugin/commit/34f7ce264bca34ac0aa26918c681a90ad57b446c))

- **svi**: Keep an imported SVI VLAN link only while that VLAN is a candidate
  ([`e8a7e75`](https://github.com/marcinpsk/netbox-nso-plugin/commit/e8a7e75427624cd280003397b9b099234965939a))

- **svi**: Skip the adapter NED lookup when SVI form fields are invalid
  ([`a6ecd87`](https://github.com/marcinpsk/netbox-nso-plugin/commit/a6ecd8732ebf995327e67acd0d042337f12ad69c))

- **views**: Report a blocked SVI or subinterface snapshot as unsent
  ([`78c30d6`](https://github.com/marcinpsk/netbox-nso-plugin/commit/78c30d656a7650a4de89db47e6430b133f7aeef4))

### Chores

- **ci**: Bump the actions group with 2 updates
  ([`cf96fd3`](https://github.com/marcinpsk/netbox-nso-plugin/commit/cf96fd344d86109f386db87c74ee81affbfd30ec))

- **deps**: Bump jsdom in the js-minor-patch group
  ([`1b105b9`](https://github.com/marcinpsk/netbox-nso-plugin/commit/1b105b915ed6a1d9652cb02e1e819bd639749e06))

- **opengrep**: Require setUp to chain to IntentPushResetMixin
  ([`5f627fb`](https://github.com/marcinpsk/netbox-nso-plugin/commit/5f627fba49b3ef0dc68167e85e1c191ab9a92fbd))

- **opengrep**: Track VLAN identity through reassignment with an astroid check
  ([`176f35e`](https://github.com/marcinpsk/netbox-nso-plugin/commit/176f35ec349bde7d9a7547a6edd4bd71fc85fca6))

### Documentation

- **opengrep**: State the loop back-edge limit of the VLAN flow check
  ([`ddff24e`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ddff24eb6caffc994a6eff0ee1c81c57c59cf261))

- **opengrep**: State the real loop limit of nso-vlan-identity-flow
  ([`c1cef6e`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c1cef6e5a5739297b1608f084008ce5b2e98ab18))

### Performance Improvements

- Validate owned SVI and subinterface snapshots against one identity index per device
  ([`aae311a`](https://github.com/marcinpsk/netbox-nso-plugin/commit/aae311ab326db05708ffa5163a6e821e57228245))

- **opengrep**: Resolve VLAN flow provenance as a per-module fixpoint
  ([`138cf57`](https://github.com/marcinpsk/netbox-nso-plugin/commit/138cf571c13d96e144a38765ee2f2fc105227baa))

- **ownership**: Check only native anchor loss for owned SVIs and subinterfaces
  ([`c300a72`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c300a725f2b2cdc91826200852b91092fe9a94aa))

### Testing

- Chain setUp to IntentPushResetMixin in SVI and subinterface flow tests
  ([`07f3417`](https://github.com/marcinpsk/netbox-nso-plugin/commit/07f34177c06e12bdeb2353d91d7f910533f472ac))

- **opengrep**: Allow only the builtin rule roots the rules use
  ([`eec8d33`](https://github.com/marcinpsk/netbox-nso-plugin/commit/eec8d33dd63499b16972a49ba4a0205dc651f0fb))

- **opengrep**: Bound VLAN flow chain resolutions instead of wall-clock time
  ([`ebb2a03`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ebb2a03c47e6fc79f07b10dee8ddd19cb5e5ecd1))

- **opengrep**: Skip defined method names and allow super as rule roots
  ([`d6e98c9`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d6e98c96ceb397deddfa7ce0f764f96ab7a6114b))


## v1.6.0 (2026-09-26)


## v1.5.0 (2026-09-25)

### Bug Fixes

- Cover delivery push definitions in review rule
  ([`6dbc321`](https://github.com/marcinpsk/netbox-nso-plugin/commit/6dbc32198f90d6449bac20eb804413b4c55c9fa5))

- Fence provision claims and tighten review checks
  ([`d45f79d`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d45f79d236f2d311ebc48d0fb98345392dddd7bd))

- Resolve plugin review findings
  ([`b4781ca`](https://github.com/marcinpsk/netbox-nso-plugin/commit/b4781cac7e3ce13e2266a707e03decc5e11551a7))

- Resolve plugin review followups
  ([`b93325c`](https://github.com/marcinpsk/netbox-nso-plugin/commit/b93325c1fe9ded1ca43cea77cb517afa7a22ebf1))

- Return competing provision claim details
  ([`3012d13`](https://github.com/marcinpsk/netbox-nso-plugin/commit/3012d13020ca184fb13bc73e30d59ca1cfda8338))

- Serialize provision attempts and validate renderer loops
  ([`688e5fb`](https://github.com/marcinpsk/netbox-nso-plugin/commit/688e5fb4bc8bfad80c93c47652cc3d6bd1209590))

- **api**: Reject a non-object request body with HTTP 400
  ([`318a50f`](https://github.com/marcinpsk/netbox-nso-plugin/commit/318a50f149f2ed9477bf8f6ed480997d656b358d))

- **onboarding**: Ask the adapter before closing a new provision claim
  ([`7291006`](https://github.com/marcinpsk/netbox-nso-plugin/commit/72910067a05b913dbaba1e54dbbf2dbaae4245f4))

- **ownership**: Detach a malformed BGP manifest when ownership is relinquished
  ([`7ff49a8`](https://github.com/marcinpsk/netbox-nso-plugin/commit/7ff49a80d317b2c6117f35637cac05d6d5ba5dee))

- **ownership**: Keep native NetBox metadata out of reowned overlays
  ([`2f8ee44`](https://github.com/marcinpsk/netbox-nso-plugin/commit/2f8ee44ea8523e46f133bdf3ac9a321db21740fb))

- **ownership**: Replan lifecycle actions under the lock and match overlays by natural key
  ([`87288c8`](https://github.com/marcinpsk/netbox-nso-plugin/commit/87288c81895e4c83f94f7eb591739e1c65175c59))

- **ownership**: Skip a malformed BGP identity when maintaining manifests
  ([`5ad7468`](https://github.com/marcinpsk/netbox-nso-plugin/commit/5ad74683e866d2480d984332799711d7cbe6936b))

- **review-patterns**: Scan explicit paths in the Python checkers
  ([`eb27ae2`](https://github.com/marcinpsk/netbox-nso-plugin/commit/eb27ae2b9091342b67e972ad99fddb24e6a6922a))

- **scripts**: Expand an empty path array portably under set -u
  ([`0cf7634`](https://github.com/marcinpsk/netbox-nso-plugin/commit/0cf76347f42f3afce23caf273e438b8a02abad56))

- **signals**: Mark IS-IS flex-algo and interface deletes as deletion origin
  ([`ae12b7b`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ae12b7bd57490f19a76bb5f5fd0e3aa4f142bf5c))

### Chores

- **opengrep**: Guard deletion receivers and cover every model signal
  ([`1804644`](https://github.com/marcinpsk/netbox-nso-plugin/commit/1804644ec83733a4ab88be2a049693d016ce4816))

- **opengrep**: Report request.data reads outside the body validator
  ([`65ba668`](https://github.com/marcinpsk/netbox-nso-plugin/commit/65ba668b2661ea81386cd2c5a8f717930d8c4fb4))

- **opengrep**: Require validation before a persisted overlay signature
  ([`0fffc52`](https://github.com/marcinpsk/netbox-nso-plugin/commit/0fffc52f64f0a331090b73302fcf7b168123c11c))

### Continuous Integration

- Run the OpenGrep review patterns in the lint workflow
  ([`f73861a`](https://github.com/marcinpsk/netbox-nso-plugin/commit/f73861a2fbe893bc8bcb87ecc39c2fd23f726e96))

- **contract**: Give the live adapter its diagnostic key
  ([`5566188`](https://github.com/marcinpsk/netbox-nso-plugin/commit/5566188c33e28f5cc29358373cfc6b757622cb9e))

### Refactoring

- **intent-state**: Drop a None check that cannot be true
  ([`0b25373`](https://github.com/marcinpsk/netbox-nso-plugin/commit/0b25373dfe5bfdab0ac6aa208b0168efb4255ba0))

### Revert

- **ci**: Keep OpenGrep out of the GitHub Actions workflows
  ([`3a35fa2`](https://github.com/marcinpsk/netbox-nso-plugin/commit/3a35fa2fefe2d6f92f749847a53f0cae978bfa71))

### Testing

- Tighten three review-flagged fixtures
  ([`5224192`](https://github.com/marcinpsk/netbox-nso-plugin/commit/52241923c2806afef4d082c16ab0b7b0280932aa))

- **bgp**: Own the valid peer before the malformed-peer ownership audit
  ([`2a62c0d`](https://github.com/marcinpsk/netbox-nso-plugin/commit/2a62c0de9f3f184aa7175f988815d0fe3eeb321d))

- **ci**: Fail when a GitHub workflow runs OpenGrep or pre-commit
  ([`ade3070`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ade30701ecbc9a130d04115c67ab2f62d661748c))

- **onboarding**: Build provision attempts through one fixture
  ([`99d72df`](https://github.com/marcinpsk/netbox-nso-plugin/commit/99d72df42aec24b49811e89ed2f11d340b11435b))

- **onboarding**: Prove a new claim is visible to another connection before send
  ([`bacc440`](https://github.com/marcinpsk/netbox-nso-plugin/commit/bacc440c717e6d1efea5cf7b2560530c6895520d))

- **renderer-writer**: Merge exceptional entry states in the stale-plan guard
  ([`84cabf4`](https://github.com/marcinpsk/netbox-nso-plugin/commit/84cabf464dbfaa30c34a1d795f5fe0e02d056436))

- **renderer-writer**: Read every expression and consumer form in the stale-plan guard
  ([`42da375`](https://github.com/marcinpsk/netbox-nso-plugin/commit/42da375b92dccdc6a1de217d19a58145602a7c42))

- **structure**: Remove the unused flow-insensitive plan collectors
  ([`4956480`](https://github.com/marcinpsk/netbox-nso-plugin/commit/4956480b9186f1480b64731c2d4bad429cdba935))


## v1.4.0 (2026-09-22)

### Bug Fixes

- **opengrep**: Cover validated adapter entry loops
  ([`3e4b28c`](https://github.com/marcinpsk/netbox-nso-plugin/commit/3e4b28c90cf3f399e86d6073beb927e4ed39cf59))

- **reconcile**: Preserve routing import contracts
  ([`e2e2db4`](https://github.com/marcinpsk/netbox-nso-plugin/commit/e2e2db4640fafeea44267b31786eaf8bb638ebf8))

- **reconcile**: Reject duplicate adapter identities
  ([`ee101ff`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ee101ff0d58268fc3d618c646dea9474cf040af5))

- **redistribution**: Reject incomplete adapter identities
  ([`1b88011`](https://github.com/marcinpsk/netbox-nso-plugin/commit/1b88011a7a4b1d16f383e8fbe0732ce349252111))

- **redistribution**: Validate adapter entry collections
  ([`e9e263d`](https://github.com/marcinpsk/netbox-nso-plugin/commit/e9e263dcbb0c4b40f4838d56c3f5ecfe6bb90ce1))

- **tests**: Read and write text files with an explicit encoding
  ([`8e0b5e6`](https://github.com/marcinpsk/netbox-nso-plugin/commit/8e0b5e6106a8895bc2b30fbdd9d0dd12ed9fd152))

### Chores

- **ci**: Bump the actions group with 3 updates
  ([`e91374f`](https://github.com/marcinpsk/netbox-nso-plugin/commit/e91374f9594dcb6887cc5c4373a9a19236a5d5dc))

- **deps**: Bump jsdom in the js-minor-patch group across 1 directory
  ([`a978b9b`](https://github.com/marcinpsk/netbox-nso-plugin/commit/a978b9b6c9aaa12ada1599e4cdaf90bd9c10ac89))

- **deps**: Bump the python-minor-patch group with 2 updates
  ([`8919839`](https://github.com/marcinpsk/netbox-nso-plugin/commit/89198399d7d39ce4540b84c2008526ba63472325))

- **deps**: Bump vitest from 4.1.11 to 5.0.1
  ([`d6a19d8`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d6a19d86726ec06f3c3e54879f55243622e91e43))

### Testing

- Pin the behaviour behind four declined review findings
  ([`8a89bdc`](https://github.com/marcinpsk/netbox-nso-plugin/commit/8a89bdc185c4046c2c6c5512a7a4d3fac87aa4f6))

- **ownership**: Use a serializable VRF subtest label
  ([`2621ab2`](https://github.com/marcinpsk/netbox-nso-plugin/commit/2621ab2416d4c270e12f4da46a23d7340f085aaa))

- **review**: Exercise audit boundaries and strict VLAN IDs
  ([`ebf01af`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ebf01af7c76f243154bca772b17200d382e50a76))


## v1.3.1 (2026-09-17)

### Bug Fixes

- Preserve device values on first redistribution import
  ([`b94c1e4`](https://github.com/marcinpsk/netbox-nso-plugin/commit/b94c1e4778e64eccfce535df34b2fc852627ee2c))

- Preserve intent mutation invariants
  ([`35ef81d`](https://github.com/marcinpsk/netbox-nso-plugin/commit/35ef81d185439b9d5c417eda9eea55042a459991))

- Retry stale reconciler acquisitions
  ([`a3f6106`](https://github.com/marcinpsk/netbox-nso-plugin/commit/a3f6106df0816b790cbfe3eaaa4ed4222d681039))

- **adapter-client**: Refuse malformed IS-IS and BFD documents before reshaping them
  ([`4098875`](https://github.com/marcinpsk/netbox-nso-plugin/commit/409887559d25f3db3759bd9bbf78999e475a008f))

- **bfd**: Avoid unused owned profiles
  ([`d254beb`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d254bebb0b0a4fe342cde15a2e044ddbbf4d433b))

- **bgp**: Reject duplicate adapter identities
  ([`8dadb52`](https://github.com/marcinpsk/netbox-nso-plugin/commit/8dadb52b6bfd7e94bf9b3c5cb101f3ee36ea71b8))

- **bgp**: Restore recreated template families
  ([`f4c4387`](https://github.com/marcinpsk/netbox-nso-plugin/commit/f4c4387eee58edccfe7d8cbf3599e218b21f80a6))

- **l2**: Refuse malformed numeric service and SAP fields before planning
  ([`2227298`](https://github.com/marcinpsk/netbox-nso-plugin/commit/2227298749d157eee85f0320ddb6b9de1786286d))

- **l2**: Refuse malformed service and SAP shapes instead of skipping them
  ([`8e7351e`](https://github.com/marcinpsk/netbox-nso-plugin/commit/8e7351e43f16ec345967e5fe75c69985276baa00))

- **l2**: Refuse unsupported service types before native persistence
  ([`b9f203a`](https://github.com/marcinpsk/netbox-nso-plugin/commit/b9f203a8f752a8748c7f71643c76a2a69ec87ff6))

- **mtu**: Validate document shape and MTU ranges before planning
  ([`a46ff28`](https://github.com/marcinpsk/netbox-nso-plugin/commit/a46ff28a67ffbde57a78777ff37063db874c4865))

- **mtu**: Validate every payload entry before the unknown-interface skip
  ([`d0a0ecb`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d0a0ecbbd3c213a6c7b18a0273d85e77fb0e64a1))

- **reconcile**: Validate imported routing intent
  ([`e6976d0`](https://github.com/marcinpsk/netbox-nso-plugin/commit/e6976d0dd826a137273008afffb05288b82f8895))

- **redistribution**: Recreate accepted state coherently
  ([`0c7c77f`](https://github.com/marcinpsk/netbox-nso-plugin/commit/0c7c77ff131d302bf039b45d9570efd5555b2cb3))

- **route-policy**: Retry stale acquisition
  ([`4bb8365`](https://github.com/marcinpsk/netbox-nso-plugin/commit/4bb8365d85d002455df11b10eac29dd6c30fde85))

- **views**: Require the IPAM permission before the IP Accept view writes the native address
  ([`c13d773`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c13d7730bbaf7b28e6202aba920d99f6e155102e))

- **views**: Show an unknown Vault secret version as v? in the verify messages
  ([`9c157fd`](https://github.com/marcinpsk/netbox-nso-plugin/commit/9c157fdd18a376963fb5b8e7dfec811e8dc38c61))

### Chores

- **deps**: Bump the python-minor-patch group across 1 directory with 9 updates
  ([`231cbde`](https://github.com/marcinpsk/netbox-nso-plugin/commit/231cbde3884bc3ce2bce6ba795a3d7f765aef054))

### Testing

- **interface-ip**: Enable delivery assertions
  ([`703104a`](https://github.com/marcinpsk/netbox-nso-plugin/commit/703104a2656cface09840ea2be58300d316a526b))

- **ip-autoassign**: Assert the allocation push reaches the adapter
  ([`b1bf5cf`](https://github.com/marcinpsk/netbox-nso-plugin/commit/b1bf5cf01ff94139154e55cb56a0feb40b30fffe))

- **l2**: Pin that a frozen plan fails closed on a payload mutated after planning
  ([`6e95cee`](https://github.com/marcinpsk/netbox-nso-plugin/commit/6e95cee39260bf843c9e9d27a5e9beed9c8810e8))

- **lifecycle**: Drive operator edits through the real field-edit view
  ([`8e0d402`](https://github.com/marcinpsk/netbox-nso-plugin/commit/8e0d4022d20122358f452568a089472761b7035d))

- **manifest**: Assert both manifest rows retire
  ([`aaf0949`](https://github.com/marcinpsk/netbox-nso-plugin/commit/aaf09490fa94edc449ea6076834e8e83b58389b5))

- **review**: Preserve plan cardinality and retry count
  ([`12d78ff`](https://github.com/marcinpsk/netbox-nso-plugin/commit/12d78ff229af2f14a9ff8fe74dd2d273c46f82fa))

- **route-policy**: Pin that unowned entry replacement keeps intent and revision
  ([`5cf4e97`](https://github.com/marcinpsk/netbox-nso-plugin/commit/5cf4e978c8c17eeb278b166e0c65685ca05271f0))

- **route-policy**: Prove a first cross-device acquisition advances only the route-policy scope
  ([`115b63d`](https://github.com/marcinpsk/netbox-nso-plugin/commit/115b63debca42249f0cf1214354bfb7cf1946f3b))

- **signals**: Pin intent scheduling guards
  ([`e7196e3`](https://github.com/marcinpsk/netbox-nso-plugin/commit/e7196e3dea7be212fafcbb270bf35bf0500cbe4c))

- **static-route**: Lock each owned overlay before the native update through the exact writer
  ([`7a5c296`](https://github.com/marcinpsk/netbox-nso-plugin/commit/7a5c296b884003c0bf6b6efacedba30d12492805))

- **structure**: Guard defaulted mapping lookups and validation inside skip loops
  ([`d21a3ad`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d21a3ad2182c4dd21b1a5db856ed7109f7e5722c))

- **structure**: Scope AST call scans to the enclosing function
  ([`e0bcf4f`](https://github.com/marcinpsk/netbox-nso-plugin/commit/e0bcf4fa789edb4ea2fb43db71d218bac3585d2f))

- **structure**: Walk class bodies as part of the enclosing scope
  ([`76228da`](https://github.com/marcinpsk/netbox-nso-plugin/commit/76228da4e6bff9c06cec4e248db0eae67136eb4b))


## v1.3.0 (2026-09-12)

### Bug Fixes

- Fence adapter registration and preserve unrelated apply attempts
  ([`c1b9240`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c1b9240cbf8a37360e22a178e0e4128302e49a06))

- Protect refresh snapshots and remove duplicate SNMP refusals
  ([`ba2b369`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ba2b369a54aa0fd82c8379e933ffd69f95324275))

- Resolve renderer writer and VLAN review findings
  ([`fc83e39`](https://github.com/marcinpsk/netbox-nso-plugin/commit/fc83e39e469bf589372f1fb8519ab95953962338))

- **adapter-client**: Refuse a non-positive apply generation id
  ([`7db8e34`](https://github.com/marcinpsk/netbox-nso-plugin/commit/7db8e34762c0dad0330da9be3cab3621a88aabdf))

- **apply**: Keep definitive refusals out of replay
  ([`c3d869c`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c3d869c4ddf660180b8db7d4533637073fb8a6fb))

- **apply**: Validate the unknown attempt ids of the replay response too
  ([`1c7f363`](https://github.com/marcinpsk/netbox-nso-plugin/commit/1c7f363fe9a4cc75f4ed1657a9907285122b36d3))

- **drain**: Select compaction candidates from compactable spans
  ([`54233a0`](https://github.com/marcinpsk/netbox-nso-plugin/commit/54233a0d494f59cf8851499792c3d3b0152a02b7))

- **intent**: Resolve tagged-VLAN anchor devices with set queries
  ([`b775216`](https://github.com/marcinpsk/netbox-nso-plugin/commit/b775216e49263bac203d69ed78c901fa284df245))

- **management**: Protect the source fence from a stale full save
  ([`4c7c24d`](https://github.com/marcinpsk/netbox-nso-plugin/commit/4c7c24d80f28fc6e90f7f1a86e38f7570c83a1da))

- **route-policy**: Gate the shared root mutation on the actual fill decision
  ([`6a84de4`](https://github.com/marcinpsk/netbox-nso-plugin/commit/6a84de44e7ccbd385afcdf2a7186ce0a089104fb))

- **route-policy**: Predict a root attribute write only when the plan fills the root
  ([`5d54ffa`](https://github.com/marcinpsk/netbox-nso-plugin/commit/5d54ffa2ef76eac2d512f79b95d35b514ed48c58))

- **snmp**: Keep an unpushable owned row owned and let delivery refuse the snapshot
  ([`9638140`](https://github.com/marcinpsk/netbox-nso-plugin/commit/96381408e87fb0952b6e05fd0dc8b5ac5799e01c))

- **svi**: Skip a repeated interface name before planning its writes
  ([`0fd9e72`](https://github.com/marcinpsk/netbox-nso-plugin/commit/0fd9e724aa5bdb696407a1bd4ccfbbbdd790651c))

- **vlan**: Preload the relations the switchport and VLAN planners consume
  ([`952c685`](https://github.com/marcinpsk/netbox-nso-plugin/commit/952c68523fbf0e5058a29f63c71247350a272fd2))

- **vlan**: Preload the VLAN groups the switchport executor reads
  ([`a1d5037`](https://github.com/marcinpsk/netbox-nso-plugin/commit/a1d50376eed2bd9df95edbd05fb9cf3311d801dc))

- **vlan**: Reject malformed switchport fields before planning
  ([`aa9b925`](https://github.com/marcinpsk/netbox-nso-plugin/commit/aa9b925785cac284811bc480a2349628becb48f8))

- **vlan**: Track reported attachment identities
  ([`c447296`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c447296e4c25b5f88e5e7a72e76371b3326795c7))

### Chores

- **ci**: Bump python-semantic-release/python-semantic-release
  ([`695fe93`](https://github.com/marcinpsk/netbox-nso-plugin/commit/695fe93cf0a1adbbad14cf2aaec9e6751c134584))

### Refactoring

- **management**: Drop the unused CRUD-active marker
  ([`d587b3d`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d587b3d3b7a0e1286632d448c10303a5c2b544d1))

### Testing

- **gated-reconcile**: Fail the VLAN planner in the category skip-fallback test
  ([`2cda599`](https://github.com/marcinpsk/netbox-nso-plugin/commit/2cda599ccc44a3d9a4a45ea356e349aa801e5729))

- **intent-state**: Pin one cold parse per DML guard cache
  ([`4300350`](https://github.com/marcinpsk/netbox-nso-plugin/commit/4300350bb4bec1abb99e61071017468303e1f09f))

- **intent-state**: Pin the parse cache on a registered insert shape
  ([`9ae0a4c`](https://github.com/marcinpsk/netbox-nso-plugin/commit/9ae0a4c05b3e404cc564238a77f0da4baa777f3f))

- **onboard**: Pin that terminal onboarding evidence bumps no intent scope
  ([`ff8a1d5`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ff8a1d5ad451350b9ad68ad98d843dc5d7b49b93))

- **static-route**: Pin the adapter-id guard through the exact writer
  ([`a0a409d`](https://github.com/marcinpsk/netbox-nso-plugin/commit/a0a409d61f424c23015d6f1efe90a5255cb00054))

- **sync-cache**: Target the stale management row
  ([`439c0b1`](https://github.com/marcinpsk/netbox-nso-plugin/commit/439c0b1e50b91b2fd9d03ca9390b74556b1243c6))


## v1.2.0 (2026-09-07)

### Bug Fixes

- Preserve review failure recovery and allocation progress
  ([`f173b9d`](https://github.com/marcinpsk/netbox-nso-plugin/commit/f173b9dcaf9f65759b4921eb614b15444d322560))

- **bgp**: Lock peer-template states before reading their transition inputs
  ([`bc55b04`](https://github.com/marcinpsk/netbox-nso-plugin/commit/bc55b043e0893f18ba14c94c6ecc58f1bb372f3c))

- **reconcile**: Address locking and refresh review findings
  ([`57826e7`](https://github.com/marcinpsk/netbox-nso-plugin/commit/57826e79d383e0fecd02d652d168f2066c4762ed))

- **reconcile**: Supply IS-IS and OSPF family plans to the read gates
  ([`5357283`](https://github.com/marcinpsk/netbox-nso-plugin/commit/535728385ad55e323e0175ea1e4e22bc81bc8bc9))

- **redistribution**: Keep the policy footprint's device ids after the merge
  ([`eeb7eac`](https://github.com/marcinpsk/netbox-nso-plugin/commit/eeb7eac03ac9ed8721c3614eb5dcd173353ba22e))

- **settlement**: Sweep every deploying scope and close the evidence worker's connection
  ([`e658480`](https://github.com/marcinpsk/netbox-nso-plugin/commit/e6584803a985fa70e1cbed36951f83a98dd174ae))

- **static-route**: Keep deploying siblings pending on confirmed drift
  ([`611cdcd`](https://github.com/marcinpsk/netbox-nso-plugin/commit/611cdcd44795839051f48270f85db19d47b5ffd9))

### Testing

- **bgp**: Move the template Accept race into the outbox concurrency module
  ([`f787e16`](https://github.com/marcinpsk/netbox-nso-plugin/commit/f787e16dfd02834bd65922b3bc8d6f2bbf215900))

- **outbox**: Give the delete-lock barrier the shared 30 s wait budget
  ([`5c1729a`](https://github.com/marcinpsk/netbox-nso-plugin/commit/5c1729a4da9ccd2a62c8ad286ced4117b13d06b9))

- **read-gate**: Assert scoped planner failure propagation
  ([`e55f9cc`](https://github.com/marcinpsk/netbox-nso-plugin/commit/e55f9cca7e718608534601243f0203311931ec4a))

- **settlement**: Cover whole-second apply evidence in the escalation timeout
  ([`0a35208`](https://github.com/marcinpsk/netbox-nso-plugin/commit/0a35208761fd9b0a6d21746465f80a3d2234d718))


## v1.1.0 (2026-09-01)

### Bug Fixes

- **adapter**: Reject non-positive generation identities
  ([`2f18c02`](https://github.com/marcinpsk/netbox-nso-plugin/commit/2f18c0249d9bf6e4f289d09d850150988a342791))

- **adapter**: Resolve generation review findings
  ([`0cc5e77`](https://github.com/marcinpsk/netbox-nso-plugin/commit/0cc5e77cd4cff2d44747255c39ffd9730a13ae0b))

- **adapter**: Validate generation identities
  ([`9c2e2bd`](https://github.com/marcinpsk/netbox-nso-plugin/commit/9c2e2bde7187330901720acc97741f6934fdc1f8))

- **adapter-client**: Reject wrong-typed settlement_cohort values
  ([`43d2aac`](https://github.com/marcinpsk/netbox-nso-plugin/commit/43d2aacc9126877f14d706adff771d330841e1fb))

- **apply**: Close the promotion, accept, and VLAN lock-order hazards
  ([`645c9c0`](https://github.com/marcinpsk/netbox-nso-plugin/commit/645c9c0a1998c3848f8623573f622349628589d3))

- **apply**: Release the rows no generation promoted when the head job is bad
  ([`5b13c13`](https://github.com/marcinpsk/netbox-nso-plugin/commit/5b13c13b80fa7fa4a5c9b17e97da5816a21d4c61))

- **apply**: Resolve review findings
  ([`2800646`](https://github.com/marcinpsk/netbox-nso-plugin/commit/2800646717681c2e95b99c948eb6d1196886cacc))

- **apply**: Resolve the PR #20 review wave on the repair subsystem
  ([`7a7f535`](https://github.com/marcinpsk/netbox-nso-plugin/commit/7a7f5352b10d68a270a9250c449ab91881f6acee))

- **apply**: Resolve the PR #20 second and third review waves
  ([`2394ff5`](https://github.com/marcinpsk/netbox-nso-plugin/commit/2394ff54c48ea1ab1dd7c43fd601db282c57714f))

- **apply**: Roll back malformed no-op partitions
  ([`282eade`](https://github.com/marcinpsk/netbox-nso-plugin/commit/282eadef4cec025ced56cd1e10ad3fd6bbc4055c))

- **apply**: Roll back malformed no-op results
  ([`9b2a5b5`](https://github.com/marcinpsk/netbox-nso-plugin/commit/9b2a5b5ee07960c73e6769d68ae7ce5351ec0e4b))

- **apply**: Type the Apply refusals so the handler can rebuild their wording
  ([`0352888`](https://github.com/marcinpsk/netbox-nso-plugin/commit/035288860b77dabd30d730970377e1897cc8d14a))

- **commands**: Bound the watermark advance and name a stall
  ([`dea1efc`](https://github.com/marcinpsk/netbox-nso-plugin/commit/dea1efc01e8eed226f3157a8bea1b21f119c8e6a))

- **contract**: Advance generation endpoint pin
  ([`6be3a53`](https://github.com/marcinpsk/netbox-nso-plugin/commit/6be3a538b2fb7b6115003bf5ba9aafc8de086f30))

- **deploy**: Preserve active claim recovery
  ([`426430e`](https://github.com/marcinpsk/netbox-nso-plugin/commit/426430eb4bb51bec7d1f028539f40eaecadaf784))

- **deployment**: Bound gate transitions
  ([`779fa7d`](https://github.com/marcinpsk/netbox-nso-plugin/commit/779fa7d82aafc6642fd0bc59f8eb5a6e2f2ad590))

- **deployment**: Keep plugin delivery outside transactions
  ([`e4e3e36`](https://github.com/marcinpsk/netbox-nso-plugin/commit/e4e3e3616158e8d1cc9f5b915216906a345e3437))

- **deployment**: Roll back refused HTTP mutations
  ([`f9d22af`](https://github.com/marcinpsk/netbox-nso-plugin/commit/f9d22af7fa82a9d5ddac98cfdfae215064302573))

- **drain**: Keep the first successful sequence the selector names
  ([`882ca87`](https://github.com/marcinpsk/netbox-nso-plugin/commit/882ca87fdcb5c73ef33b09a095874a536dceda73))

- **drain**: Keep the latency chain out of the caller's capture
  ([`2bf1283`](https://github.com/marcinpsk/netbox-nso-plugin/commit/2bf1283759f8031442710eebd24627858caae80a))

- **drain**: Restore the recorder the Apply selector reads
  ([`f542fc1`](https://github.com/marcinpsk/netbox-nso-plugin/commit/f542fc18f04419a62b7c9c384494a9c1b88170cb))

- **gate**: Return the quiesce refusal as json the tab can read
  ([`09af80b`](https://github.com/marcinpsk/netbox-nso-plugin/commit/09af80b91c42ee56ec781f12c3049eb10c739df0))

- **intent**: Close review race gaps
  ([`12db008`](https://github.com/marcinpsk/netbox-nso-plugin/commit/12db00880322f911a70d9fde2400d83ab9205105))

- **intent**: Enforce deletion and edit invariants
  ([`b3d3a4c`](https://github.com/marcinpsk/netbox-nso-plugin/commit/b3d3a4c5e01760dfbd239e39c78db18e0cb8cc46))

- **intent**: Preserve deployment claim semantics
  ([`28fdbc0`](https://github.com/marcinpsk/netbox-nso-plugin/commit/28fdbc0df4420d2b83328e8d54cbd95600a4edfc))

- **intent**: Preserve scoped deployment state
  ([`c91f35a`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c91f35aeeefdbaffad0206703347e615a0d5b009))

- **o3c**: Redact the store credential from the adapter log text
  ([`6bc2795`](https://github.com/marcinpsk/netbox-nso-plugin/commit/6bc279548a6824f8928a9d87ae749cef1adff77c))

- **outbox**: Clarify maintenance operations
  ([`88d9f8e`](https://github.com/marcinpsk/netbox-nso-plugin/commit/88d9f8ecab33fb621cccf9321a6d61f49c7cea4a))

- **outbox**: Harden deployment boundary handling
  ([`3a02560`](https://github.com/marcinpsk/netbox-nso-plugin/commit/3a025608b333fb9d351863d7d396a6b247e1c655))

- **reconcile**: Run the step-4 settlers under the intent-push suppression
  ([`78b2fd7`](https://github.com/marcinpsk/netbox-nso-plugin/commit/78b2fd754723dcbce80cce6b24a26b040db9097f))

- **reconcile**: Write both coarse verdicts through a compare-and-set
  ([`89dab38`](https://github.com/marcinpsk/netbox-nso-plugin/commit/89dab38c17cc31de6a9b0753991e757072e88025))

- **restore**: Preserve adapter failure guidance
  ([`51a0da2`](https://github.com/marcinpsk/netbox-nso-plugin/commit/51a0da2875d7dc80feb9f46595b6ea81b663818d))

- **review**: Bound apply polling and repair regressions
  ([`a32d181`](https://github.com/marcinpsk/netbox-nso-plugin/commit/a32d1816bfd9794a6ebf790fed2cbe238010a048))

- **review**: Close apply boundary gaps
  ([`657962b`](https://github.com/marcinpsk/netbox-nso-plugin/commit/657962ba05baa1e8445e9f9b90c078e5fd908e2c))

- **review**: Close deployment gate review gaps
  ([`6cd426c`](https://github.com/marcinpsk/netbox-nso-plugin/commit/6cd426cee1e5eac97f0adb54903236be79cfa8c1))

- **review**: Harden apply generation handling
  ([`b9be568`](https://github.com/marcinpsk/netbox-nso-plugin/commit/b9be568b95c817a8f5b31b910b141e90edd41fd7))

- **review**: Harden deployment activation
  ([`0675ecb`](https://github.com/marcinpsk/netbox-nso-plugin/commit/0675ecb7255c0aa3ef97f4136e477b25604c4bcd))

- **review**: Harden deployment and outbox test seams
  ([`adfe7a8`](https://github.com/marcinpsk/netbox-nso-plugin/commit/adfe7a86b8d6b1e22d28fd4f77400c46bc3ddb98))

- **review**: Make deployment locking fair
  ([`8ac2170`](https://github.com/marcinpsk/netbox-nso-plugin/commit/8ac2170985e582856e5c8248016ca4df7a3cce7f))

- **review**: Pause scheduled maintenance cleanly
  ([`7f3c6cb`](https://github.com/marcinpsk/netbox-nso-plugin/commit/7f3c6cb0422f8c5195ab7695e8950db8a2a6c7b9))

- **review**: Require a valid apply head job
  ([`2fb6458`](https://github.com/marcinpsk/netbox-nso-plugin/commit/2fb6458d7967cac6ec59103c243898b81fc83734))

- **review**: Resolve the apply-selector review findings
  ([`39a741a`](https://github.com/marcinpsk/netbox-nso-plugin/commit/39a741a7a6f6ce1dbec810d1da61201753de499d))

- **review**: Resolve the o3 review findings and guard outage compaction
  ([`07e7426`](https://github.com/marcinpsk/netbox-nso-plugin/commit/07e742626c6355f94f5f58b778cf2db40f202be4))

- **review**: Scope deployment waiters to the database
  ([`2c454c6`](https://github.com/marcinpsk/netbox-nso-plugin/commit/2c454c6bd89324b67ca49e57b177c8cab7f389a4))

- **review**: Tolerate successful outbox worker exit
  ([`7d10299`](https://github.com/marcinpsk/netbox-nso-plugin/commit/7d102998215a3b3bd3199813ecdacd3cfcfb042d))

- **review**: Verify apply generation provenance
  ([`61949d1`](https://github.com/marcinpsk/netbox-nso-plugin/commit/61949d1ba8c138248093f2a22ce863e1481449f4))

- **tab**: Refresh the categories on any terminal chain outcome
  ([`249294e`](https://github.com/marcinpsk/netbox-nso-plugin/commit/249294e9fe6a95bd486f4498e509a8573280279a))

- **test**: Floor the push sequence before fabricating a lower receipt
  ([`17e4f7a`](https://github.com/marcinpsk/netbox-nso-plugin/commit/17e4f7ad012330f2228e691602e67faa73a507b5))

- **test**: Keep delivery seam state read-only
  ([`d0c8fb7`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d0c8fb7fa46c8765c71189d815af2eb0ec2c6d32))

- **test**: Narrow adapter port allocation race
  ([`8c9dc70`](https://github.com/marcinpsk/netbox-nso-plugin/commit/8c9dc700ad39ded38275a0f2f064edc5fea3fb94))

- **test**: Restore apply polling timeout spy
  ([`cda2dad`](https://github.com/marcinpsk/netbox-nso-plugin/commit/cda2dad235b940c179f95cb7e8c9fe49b4d3c149))

- **vlan**: Harden native intent locking
  ([`12a54c0`](https://github.com/marcinpsk/netbox-nso-plugin/commit/12a54c0328e665e9ff7f2e5b781694e879c91c20))

- **vlan**: Reject late rescope attachments
  ([`8a470bb`](https://github.com/marcinpsk/netbox-nso-plugin/commit/8a470bb6bf614f098b627109f4aff7b6f2f9e8e6))

- **vlan**: Report qinq name collisions
  ([`a515d29`](https://github.com/marcinpsk/netbox-nso-plugin/commit/a515d29da84acb67ad81e09fdbd4f7f03a82881f))

### Chores

- **deps**: Bump pymdown-extensions from 10.21.3 to 11.0.1
  ([`bf3c383`](https://github.com/marcinpsk/netbox-nso-plugin/commit/bf3c3832a98e087f404e06995fdfd8dd4361e703))

- **deps**: Bump sqlparse from 0.5.5 to 0.6.0
  ([`bdf5a73`](https://github.com/marcinpsk/netbox-nso-plugin/commit/bdf5a73e29739eb5244320e20725752a009be9ca))

### Code Style

- Drop the em-dashes from the two review-fix comments
  ([`d8e7a06`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d8e7a068bc728a70bf460d63631b957303950bc0))

- **test**: Drop the shadowing local requests import
  ([`ae2e1b0`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ae2e1b0c4d42f291d33806908f0cd8d6f9087dd6))

### Documentation

- Name trigger_apply's real signature
  ([`a97395a`](https://github.com/marcinpsk/netbox-nso-plugin/commit/a97395af1600ac3d6ee6ed92f3e611a857b21333))

- **ui**: Truthful conflict wording for the heterogeneous admission rules
  ([`6e1ba50`](https://github.com/marcinpsk/netbox-nso-plugin/commit/6e1ba50e713b4a35181a2f52d1e3f7a91ca4d686))

### Features

- **apply**: Join the manual Apply to the adapter selector contract (#1558 2c)
  ([`ddac90e`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ddac90e2ffb0132b158308bf148bc2f5a254900a))

- **outbox**: Activate per-object deletion authority for static routes
  ([`0ce36cb`](https://github.com/marcinpsk/netbox-nso-plugin/commit/0ce36cb38277d9ced6ff14b37d042b29d8d66f5e))

- **outbox**: Add the deployment gate and restore commands
  ([`0ca2162`](https://github.com/marcinpsk/netbox-nso-plugin/commit/0ca2162ee5b93a973cf9d23b3bc705acc1de9a76))

### Refactoring

- **intent**: Validate persisted claim flags
  ([`331a6a5`](https://github.com/marcinpsk/netbox-nso-plugin/commit/331a6a5a2427a04639485cebe311fef1e43c89cd))

- **outbox**: Share state authority folding
  ([`17c2335`](https://github.com/marcinpsk/netbox-nso-plugin/commit/17c2335ba02336e93fcca25b143918738b7c89c5))

### Testing

- Drop the routing patches isolate_other_scopes already installs
  ([`8dc48e1`](https://github.com/marcinpsk/netbox-nso-plugin/commit/8dc48e126bd2f3de11da997c5619a88ea30189fd))

- Exercise registered review paths
  ([`56d9c01`](https://github.com/marcinpsk/netbox-nso-plugin/commit/56d9c01e2f77fcb24d73bcd122a8dce912c27c73))

- **adapter-client**: Pin the deleted_routes default on the wire
  ([`67b04f9`](https://github.com/marcinpsk/netbox-nso-plugin/commit/67b04f9b0f64a201e92cb6854a28316c3ec1a2ad))

- **apply**: Derive page limits and drain verdicts from their constants
  ([`27250ed`](https://github.com/marcinpsk/netbox-nso-plugin/commit/27250edcbf13473186f340f31e5d8e694ece4d58))

- **apply**: Follow the device-action conflict to 409 on this branch
  ([`715f233`](https://github.com/marcinpsk/netbox-nso-plugin/commit/715f2333a74fcb2f1970cd152fde265b6600f46b))

- **apply**: Pin fail-fast SNMP ordering
  ([`24c988c`](https://github.com/marcinpsk/netbox-nso-plugin/commit/24c988ce31e6b8e67a978c6e01586d0797dfefb7))

- **apply-selector**: Patch the drain send clock the Apply now reads
  ([`d7f78df`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d7f78df54bc64c2e72423229e094d99fe81beebb))

- **contract**: Pin generation listing support
  ([`b5b5ca8`](https://github.com/marcinpsk/netbox-nso-plugin/commit/b5b5ca8f869de55096954f228fba0342e4e87e10))

- **contract**: Send required push sequence
  ([`6ac0a72`](https://github.com/marcinpsk/netbox-nso-plugin/commit/6ac0a72b08f4086b7fea6fabbf7298fabdfcda2f))

- **delivery**: Scan the receipt-literal guard on the plugin-relative path
  ([`e9b70d6`](https://github.com/marcinpsk/netbox-nso-plugin/commit/e9b70d6d1ab0d264aadd4f2ef43efe1d18192953))

- **deployment**: Harden lock worker cleanup
  ([`96ac699`](https://github.com/marcinpsk/netbox-nso-plugin/commit/96ac699b666bbe9a61f13584dc4892da2ea73c95))

- **drain**: Assert the tick's durations from the rendered log record
  ([`1f7062f`](https://github.com/marcinpsk/netbox-nso-plugin/commit/1f7062fea615e4d745c4799bffa0a6cee52cf0e8))

- **drain**: Let the gate pin's own diagnostic reach the runner
  ([`54a57b0`](https://github.com/marcinpsk/netbox-nso-plugin/commit/54a57b08cb462e3968634ef3b379c10e5a79d5d0))

- **intent**: Strengthen review regression pins
  ([`802e2ef`](https://github.com/marcinpsk/netbox-nso-plugin/commit/802e2ef77d475aafd60054244a016d01edd2f65b))

- **intent**: Use exact model save paths
  ([`3077a72`](https://github.com/marcinpsk/netbox-nso-plugin/commit/3077a729f443e3518f77ba773bcceef1a15b885b))

- **lacp**: Execute deferred no-device check
  ([`5b17ad6`](https://github.com/marcinpsk/netbox-nso-plugin/commit/5b17ad6253ac513247b97ef6e3ba775da43be7e5))

- **o3c**: Name a missing pinned-checkout file
  ([`b335129`](https://github.com/marcinpsk/netbox-nso-plugin/commit/b335129466b4c0ac024f838972030ac45969d779))

- **o3c**: Redact before truncating, and release every resource
  ([`675d6a6`](https://github.com/marcinpsk/netbox-nso-plugin/commit/675d6a67957c34a4860fe9e05a0dbce18a12aa95))

- **o3c**: Release every resource when the adapter will not die
  ([`eea75a7`](https://github.com/marcinpsk/netbox-nso-plugin/commit/eea75a7798d52173a3c53902b4aa6a4b421a71bf))

- **o3c**: Release failed class setup
  ([`c6a139b`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c6a139bd239974543a7181f6d52ff96ea7953d89))

- **o3c**: Skip the joined class when the adapter worktree is missing
  ([`d392a4e`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d392a4e91b40a11438dae860f51568368b30f72d))

- **outbox**: Assert the maintenance gate refusal
  ([`5c8a3bc`](https://github.com/marcinpsk/netbox-nso-plugin/commit/5c8a3bc1d97c2e08323ca40e64dedf1c47be34fd))

- **outbox**: Derive migration parent from the graph
  ([`d2129c5`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d2129c514889bea5113f5cd678e06db46a01858e))

- **outbox**: Exercise state cleanup on delivery
  ([`a4feeb2`](https://github.com/marcinpsk/netbox-nso-plugin/commit/a4feeb2f42f98dc4fe5a0ad5dbf915b0e92d4e96))

- **outbox**: Expect preparatory backfill outcome
  ([`760a699`](https://github.com/marcinpsk/netbox-nso-plugin/commit/760a6993fadf5986de34304fa4cd6e9e1e088382))

- **outbox**: Inject transport failures as requests errors
  ([`ba65404`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ba65404f755be0eeaf111c33e4736dd4b42ef9ab))

- **outbox**: Pin the joined cross-repository deletion authority (O3c)
  ([`0277c10`](https://github.com/marcinpsk/netbox-nso-plugin/commit/0277c10e9bf13997073af511c2ea2960428f8e89))

- **outbox**: Pin the stale-key path on the send seam
  ([`bd32465`](https://github.com/marcinpsk/netbox-nso-plugin/commit/bd32465b321dbac32c2e28b8344d8cb9be83b2a0))

- **outbox**: Point the delivery-double tests at the send seam
  ([`c547908`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c54790898d4d164e5e2e84910ecd3eccdce9ca57))

- **outbox**: Preserve authority in signal harness
  ([`9e6c6d5`](https://github.com/marcinpsk/netbox-nso-plugin/commit/9e6c6d5d5b829e68933d216ab18a4eeca4907e51))

- **outbox**: Prove the send seam is reached in the failure cases
  ([`df0c600`](https://github.com/marcinpsk/netbox-nso-plugin/commit/df0c600fae8698569f90c7e975c9e8ec62e88446))

- **reconcile**: Name the drain outcome by its constant
  ([`bb93ed0`](https://github.com/marcinpsk/netbox-nso-plugin/commit/bb93ed0d69743def114d7a8aa6e19a1383cb1ea8))

- **reconcile**: Release only the deployment gate this test activated
  ([`dc7f65d`](https://github.com/marcinpsk/netbox-nso-plugin/commit/dc7f65d25757a9765922427c3c05766dbf782ff4))

- **review**: Isolate local process regression traffic
  ([`2cbfa15`](https://github.com/marcinpsk/netbox-nso-plugin/commit/2cbfa15ba58881348c8d8ffe03afe222f216f065))

- **review**: Strengthen deployment pin checks
  ([`9039ea4`](https://github.com/marcinpsk/netbox-nso-plugin/commit/9039ea4db06516aa01682ca9ea688b591a597fec))

- **settlement**: Give the doubles the adapter's own job-id and device-id types
  ([`c073482`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c07348290645cd60ec7883ad964c63efdf93fee8))

- **settlement**: Model the paginated generations contract in the fake
  ([`5635ee8`](https://github.com/marcinpsk/netbox-nso-plugin/commit/5635ee85059b4f9405ff0be0d0797721af42a767))

- **tab**: Give the Apply-chain fixtures the real response shape
  ([`d0d9e80`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d0d9e80f879fc831b7c637565f9ef66962ad071b))

- **ui**: Accept uppercase script tags
  ([`cf2ef25`](https://github.com/marcinpsk/netbox-nso-plugin/commit/cf2ef252821f79b0a51b9880fbfb28aea4269fa6))


## v1.0.0 (2026-08-23)

### Bug Fixes

- **adapter-client**: Harden the HTTP error envelope
  ([`43efeeb`](https://github.com/marcinpsk/netbox-nso-plugin/commit/43efeeb0793637cdb4dbbdc0b1ad2ff598a36c98))

- **adapter-client**: Key transport instrumentation on the pool object
  ([`146a70c`](https://github.com/marcinpsk/netbox-nso-plugin/commit/146a70c8b4c18b6770ba463f44c448776bf95abf))

- **adapter-client**: Make the transport abort sticky across late connects
  ([`296114c`](https://github.com/marcinpsk/netbox-nso-plugin/commit/296114c2e0b21b8468ea545fd7c0587cc50f62ab))

- **adapter-client**: Raise the typed refusal for a non-JSON settlement feed
  ([`e450c68`](https://github.com/marcinpsk/netbox-nso-plugin/commit/e450c68d388cdf8fc52d5e339f20c894b6adcf15))

- **adapter-client**: Refuse a wire-body capture that carries no JSON
  ([`1672de7`](https://github.com/marcinpsk/netbox-nso-plugin/commit/1672de7f2b59599816f09677d7e16b46266f43fa))

- **adapter-client**: Validate job payloads at the client boundary
  ([`a9cefb3`](https://github.com/marcinpsk/netbox-nso-plugin/commit/a9cefb3fd8de3cafb4a968ba07fde7f4c6da3048))

- **adapter-client**: Weakly track instrumented connections
  ([`b81bcba`](https://github.com/marcinpsk/netbox-nso-plugin/commit/b81bcbaa99677baf13a45b93063796f21a9c4402))

- **commands**: Validate --scope against the delivery registry
  ([`78f58b9`](https://github.com/marcinpsk/netbox-nso-plugin/commit/78f58b90ad7ebacf01dbc31c422d22c00f31384a))

- **delivery**: Keep the waiter wake-up ahead of the import
  ([`dbc782d`](https://github.com/marcinpsk/netbox-nso-plugin/commit/dbc782d3ae59f733aee10d0b93203c77c534ad96))

- **delivery**: Never let teardown decide a push that already answered
  ([`9ad9259`](https://github.com/marcinpsk/netbox-nso-plugin/commit/9ad9259a375b399eb56b26c1768b85953b4220e2))

- **delivery**: Reject a deletion mark on a backfill-only send
  ([`4c39ce3`](https://github.com/marcinpsk/netbox-nso-plugin/commit/4c39ce34a3de2648ac28ce15e4899e1746cabe2a))

- **delivery**: Resolve the push function at call time
  ([`5725183`](https://github.com/marcinpsk/netbox-nso-plugin/commit/5725183894fb9867934a2f2679a8539edc25d96e))

- **drain**: Clear the acknowledged lineage in one transaction
  ([`bc8de1f`](https://github.com/marcinpsk/netbox-nso-plugin/commit/bc8de1f81f06290f21edcf3626fbb2cf4beeff1a))

- **intent-drift**: Compare-and-set the rollback on the armed status
  ([`848dd84`](https://github.com/marcinpsk/netbox-nso-plugin/commit/848dd84800bffb323f345611ae53628dec2b7b5c))

- **intent-drift**: Keep a failed rollback local to its own device
  ([`c78b4d0`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c78b4d06068634e42bb5a6a2b8d420e1700c1555))

- **ip-autoassign**: Report and roll back a failed push schedule
  ([`ad1b3ff`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ad1b3ff7e8b64ba192f6b4209148ad105d9fdd41))

- **jobs**: Check the free-form interior of a job's error detail
  ([`c4cd1d4`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c4cd1d48a6d7e80b5334f8f13019925519a29529))

- **jobs**: Check the free-form interior of a job's result
  ([`bf46267`](https://github.com/marcinpsk/netbox-nso-plugin/commit/bf46267a4577c0483977e4c6f138c505b1d5baba))

- **jobs**: Contain a drain error so the settlement sweep still runs
  ([`3993492`](https://github.com/marcinpsk/netbox-nso-plugin/commit/399349226308ac07feb6b6aab0885970642f4d2c))

- **migrations**: Keep the push sequence on a 0018 rollback
  ([`bc8a50e`](https://github.com/marcinpsk/netbox-nso-plugin/commit/bc8a50ed9e49e21960b7dcf4b5f479e10a4702cb))

- **reconcile**: Clamp negative outcome counts to zero
  ([`3943a42`](https://github.com/marcinpsk/netbox-nso-plugin/commit/3943a422198f81da394b9f50fc964ba0f8b78f3f))

- **reconcile**: Read apply_failed through the counts helper
  ([`79d5541`](https://github.com/marcinpsk/netbox-nso-plugin/commit/79d5541ef2e35a013adf5e4689c3db77ba5a8136))

- **reconcile**: Reject boolean outcome counts
  ([`2f7bfc0`](https://github.com/marcinpsk/netbox-nso-plugin/commit/2f7bfc051fbfc4d046261a7f09d0d23ded53a593))

- **release**: Bootstrap uv inside the PSR action container
  ([`2135e1b`](https://github.com/marcinpsk/netbox-nso-plugin/commit/2135e1be57d70e4e4aa775c03967c9e4e9d07193))

- **release**: Pin the bootstrapped uv and validate before publishing refs
  ([`958bc63`](https://github.com/marcinpsk/netbox-nso-plugin/commit/958bc638cb33a2d6ae3860c0eba9067f7db7b273))

- **release**: Pin the build job's uv to the bootstrap version
  ([`af56671`](https://github.com/marcinpsk/netbox-nso-plugin/commit/af56671c605f25fcbc6f9efd844e8a1f54ae2702))

- **resync**: Report partially restored route rows
  ([`27f213e`](https://github.com/marcinpsk/netbox-nso-plugin/commit/27f213ef20e8bd0870b47e258a85ce232900851f))

- **tab**: Correct two device-tab surfaces that misreported what happened
  ([`e7493bb`](https://github.com/marcinpsk/netbox-nso-plugin/commit/e7493bbd802e6a95632f92c8f812a338521f063c))

- **tests**: Retire delivered entries in the delivery mixin
  ([`396b1b8`](https://github.com/marcinpsk/netbox-nso-plugin/commit/396b1b81d2dc2a414290b6b30f2363011b181c34))

- **views**: Read the apply deadline through the drain send clock
  ([`8cfa809`](https://github.com/marcinpsk/netbox-nso-plugin/commit/8cfa809deba17c91f9624b0d8d321d5493574ae0))

- **views**: Rebuild the Apply refusal wording instead of serializing the exception
  ([`9d9d4a9`](https://github.com/marcinpsk/netbox-nso-plugin/commit/9d9d4a9324d5e568fc41b15d8ca7c0d6d7ea586e))

### Chores

- **ci**: Bump astral-sh/setup-uv in the actions group
  ([`8631903`](https://github.com/marcinpsk/netbox-nso-plugin/commit/8631903ab8cfdd53c3cd6b5a6c3b26d5e1c7a167))

- **deps**: Bump vitest in the js-minor-patch group
  ([`b385f21`](https://github.com/marcinpsk/netbox-nso-plugin/commit/b385f21d83de6f0b6636429f0651e9c2e108badb))

### Code Style

- **resync**: Use the workspace comment punctuation
  ([`19e36a3`](https://github.com/marcinpsk/netbox-nso-plugin/commit/19e36a34d295e8a306139805d9e5959c858f9f6f))

### Continuous Integration

- Pin ruff to the version the commit hook runs
  ([`c2cbef0`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c2cbef084f835ccf4c844924606f54276996ed88))

- **release**: Pin the uv version the release job locks with
  ([`f31f9e2`](https://github.com/marcinpsk/netbox-nso-plugin/commit/f31f9e208b68a1c386f04ff3b63ea977d4aff97d))

### Documentation

- Drop stale forced-claim wording and pin the bulk-write policy
  ([`853cde9`](https://github.com/marcinpsk/netbox-nso-plugin/commit/853cde9d24094ceccbbe0ec067b2edde1f53a9ff))

- **agents**: State the interface-write guardrail as a verifiable invariant
  ([`539835c`](https://github.com/marcinpsk/netbox-nso-plugin/commit/539835c0b60a1bb40b39a25444dd6bd29a409461))

- **signals**: Align three renderer docstrings with the render/send split
  ([`031b145`](https://github.com/marcinpsk/netbox-nso-plugin/commit/031b145a83bc63a3cade14ab3ba40836dd61cea6))

### Refactoring

- **reconcile**: Drop the unused last-apply job readers
  ([`35f2f3b`](https://github.com/marcinpsk/netbox-nso-plugin/commit/35f2f3b3f863870ea75bb4cbadac7a1c78fb3187))

### Testing

- Harden plugin review regressions
  ([`35c76d9`](https://github.com/marcinpsk/netbox-nso-plugin/commit/35c76d90629b5e9a02428cd304f7669cfa7bc8b1))

- Read repository files as UTF-8 in the source scans
  ([`913c2af`](https://github.com/marcinpsk/netbox-nso-plugin/commit/913c2afeb2076f3a0eb20e47091aaef02de3f4a4))

- Resolve the full-review test-quality findings
  ([`d582489`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d5824899e528e1613165e0ca2ec856b63abd081f))

- Three assertion-quality fixes from the full review
  ([`d00b225`](https://github.com/marcinpsk/netbox-nso-plugin/commit/d00b2255e571c48e24719c00fcc9e529c45d1239))

- **adapter-client**: Pin the routes member, not the whole wire body
  ([`6be56b8`](https://github.com/marcinpsk/netbox-nso-plugin/commit/6be56b8942ee88c800751bfab0641f76968fda10))

- **apply**: Capture preparation deadlines in call order
  ([`e2814dd`](https://github.com/marcinpsk/netbox-nso-plugin/commit/e2814ddf7ee0056286371ab5ad27a166381147d5))

- **apply**: Isolate the SNMP drain boundary
  ([`765c7b5`](https://github.com/marcinpsk/netbox-nso-plugin/commit/765c7b5bedb04bc922439303acada56423402c84))

- **apply**: Patch the drain clock seam in the deadline tests
  ([`b2ec16a`](https://github.com/marcinpsk/netbox-nso-plugin/commit/b2ec16ad0584da13721daa9a148435e93cbeb219))

- **apply**: Pin the exhausted budget against both send seams
  ([`82e9a41`](https://github.com/marcinpsk/netbox-nso-plugin/commit/82e9a411e0483967d7c3961039af55310cc7db75))

- **claim**: Pin the success hook through a coalesced route-policy claim
  ([`af547bf`](https://github.com/marcinpsk/netbox-nso-plugin/commit/af547bfb2453cf6753017e968ed9f8193dc4ec9a))

- **commands**: Pin the --scope refusal on a key the typo cannot spell
  ([`6f608be`](https://github.com/marcinpsk/netbox-nso-plugin/commit/6f608bedff52e6ed9441c2f39ae28760c1a4e724))

- **deadline**: Release the paused connect on every abort outcome
  ([`557e89f`](https://github.com/marcinpsk/netbox-nso-plugin/commit/557e89f3649d03000279e9c8b60e65da0d14e82d))

- **delivery**: Derive scope isolation from the registry instead of by hand
  ([`7d8c469`](https://github.com/marcinpsk/netbox-nso-plugin/commit/7d8c4691e1531d5c0cf8a7706f069f3a496acc90))

- **delivery**: Make the out-of-protocol header pin discriminating
  ([`5b2abd2`](https://github.com/marcinpsk/netbox-nso-plugin/commit/5b2abd20527ececd3250b683937ebc4b68b84ff6))

- **drift**: Read the drain verdict from the constant that owns it
  ([`bb87c32`](https://github.com/marcinpsk/netbox-nso-plugin/commit/bb87c329715560fbb829ca26ea8839682cfa04db))

- **guards**: Scan the two sibling AST guards on the plugin-relative path
  ([`695478d`](https://github.com/marcinpsk/netbox-nso-plugin/commit/695478d19238b4aaae0c04d0af29a4a9f18ce3cb))

- **hardening**: Close three pins that could pass while the property was broken
  ([`bbed96d`](https://github.com/marcinpsk/netbox-nso-plugin/commit/bbed96de9ec6904f621f3052511645f8815ddcf9))

- **link-role**: Assert the OSPF negative over every push call
  ([`4603285`](https://github.com/marcinpsk/netbox-nso-plugin/commit/46032858dc9af971ba08b28a8bdc988d3979d1c5))

- **link-role**: Chain setUp so the intent-push reset actually runs
  ([`80d36fe`](https://github.com/marcinpsk/netbox-nso-plugin/commit/80d36fe89ff12316cdc430aa610ffbcbfbf4e722))

- **lint**: Bind the zizmor pin to executed workflow references
  ([`45462cc`](https://github.com/marcinpsk/netbox-nso-plugin/commit/45462cc18144837511ef0c1b7086561628a8005f))

- **lint**: Pin zizmor across its four sources
  ([`5e0bf17`](https://github.com/marcinpsk/netbox-nso-plugin/commit/5e0bf172e55e62ed0e743ba88fb32d8fc3801820))

- **lint**: State the literal-pin contract of the zizmor guard
  ([`47f3454`](https://github.com/marcinpsk/netbox-nso-plugin/commit/47f345400fe1f09bd97f74c319d2f7523493b911))

- **migrations**: Restore the rollback test to the graph's leaves
  ([`623f637`](https://github.com/marcinpsk/netbox-nso-plugin/commit/623f63761aeb423a3cbc55e5d210e666455379d2))

- **mixins**: Answer isolated push_now with a settled count
  ([`2563afa`](https://github.com/marcinpsk/netbox-nso-plugin/commit/2563afaa449923697cfd7f8edf79874b76aba03d))

- **outbox**: Clean up acknowledgement appender
  ([`c2b1792`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c2b1792799050ea7822f5b7713a38cfed0a6f8cf))

- **outbox**: Make the review's eight test-quality findings real pins
  ([`cbf675d`](https://github.com/marcinpsk/netbox-nso-plugin/commit/cbf675da1ec2a92aa7e32c24a76a24df91e0f5ae))

- **outbox**: Release and join the marking writer via cleanups
  ([`fe37c6e`](https://github.com/marcinpsk/netbox-nso-plugin/commit/fe37c6ee409eb2537b08e380b55d31dfa04bbaa7))

- **outbox**: The round-trip pin follows the sequence's new reverse
  ([`b94f8fa`](https://github.com/marcinpsk/netbox-nso-plugin/commit/b94f8fa10c3b6fb1b80ea07f2443429e003ddc5d))

- **pins**: State two properties the review had to infer from the code
  ([`8c083b9`](https://github.com/marcinpsk/netbox-nso-plugin/commit/8c083b9ae93f0120e9de62ef24d92c5a393a8036))

- **release**: Read repository files with explicit utf-8
  ([`4621aa8`](https://github.com/marcinpsk/netbox-nso-plugin/commit/4621aa8a3f2fb3c1fb73bda9e3e343a2d5939796))

- **release**: Reject duplicate locked package entries
  ([`4c5c7e5`](https://github.com/marcinpsk/netbox-nso-plugin/commit/4c5c7e56aa644a03ee1db5f28228e73801829927))

- **review**: Harden release and SNMP pins
  ([`1c1e7c8`](https://github.com/marcinpsk/netbox-nso-plugin/commit/1c1e7c851498d8a6f5b0272520b16c10e57d7dda))

- **settlement**: Suppress the intent push around the logging fixture
  ([`eef8423`](https://github.com/marcinpsk/netbox-nso-plugin/commit/eef84236c73289205cd84ee3922d8cfa9495a27d))

- **signals**: Pin the AdapterError contract for direct deliver callers
  ([`5f4b3e5`](https://github.com/marcinpsk/netbox-nso-plugin/commit/5f4b3e5539bf2c13c50992cf33a0fadb29791235))

- **snmp**: Derive the delivery adapter identity
  ([`ecb584c`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ecb584c76e6f5fe6ab9fe584f234d13ad401b079))

- **snmp**: Derive the harvest adapter identity
  ([`f29bdc3`](https://github.com/marcinpsk/netbox-nso-plugin/commit/f29bdc3a0f2f3c65bde708684cc6fe8b5b3bb2ed))

- **vlan**: Reset scheduled intent state in TestVlanReconciler
  ([`9d5f91e`](https://github.com/marcinpsk/netbox-nso-plugin/commit/9d5f91e00b70559d97813a7e84692222f06adfcd))


## v0.3.0 (2026-08-18)

### Bug Fixes

- **adapter-client**: Log the transport exception type, never its text
  ([`23b396f`](https://github.com/marcinpsk/netbox-nso-plugin/commit/23b396f2813cb521d1b35c5b3e2ca81a183a0585))

- **devcontainer**: Pin netbox-test-django at a non-resolving adapter
  ([`97a298a`](https://github.com/marcinpsk/netbox-nso-plugin/commit/97a298a234ecdf76a921b112a1ed07a263295b44))

- **logging**: Survive a concurrent delete of the levels singleton
  ([`1cb8290`](https://github.com/marcinpsk/netbox-nso-plugin/commit/1cb829093c0ef787b09a6e102e516e91f6c04ad5))

- **reconcile**: Re-read the apply state after the settlement consumes a repair
  ([`c155b09`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c155b0942ee5955a62740a30980472cdb196ae65))

- **review**: Harden test and timestamp boundaries
  ([`0b76e4a`](https://github.com/marcinpsk/netbox-nso-plugin/commit/0b76e4afe3a67cc586de98cd45573972dd7258bb))

- **review**: Preserve valid sync timestamps
  ([`cad4a34`](https://github.com/marcinpsk/netbox-nso-plugin/commit/cad4a34ce9287294aff812940ba2658218013654))

- **security**: Escape the unknown-category key in the 400 body
  ([`b7cab70`](https://github.com/marcinpsk/netbox-nso-plugin/commit/b7cab70ce0263191b68b750623d98ef5d1103bdd))

- **security**: Report adapter failures by exception type, not text
  ([`226f0c2`](https://github.com/marcinpsk/netbox-nso-plugin/commit/226f0c217aae40aeb81a909282dacfa3433d8eab))

- **settlement**: Bind the reused apply probe to the device the consumer locked
  ([`aa53804`](https://github.com/marcinpsk/netbox-nso-plugin/commit/aa53804ae6567adfe80a2f39ac7b91dcf016a219))

- **settlement**: Bound a feed row with no sequence, and read back once per pass
  ([`8374d82`](https://github.com/marcinpsk/netbox-nso-plugin/commit/8374d827f7968a93cce080ab84815c0c0256e1b0))

- **settlement**: Skip a feed row with no sequence instead of stalling on it
  ([`7431567`](https://github.com/marcinpsk/netbox-nso-plugin/commit/743156749b5938e7fc68d1aaea2b3501e0eb1e0b))

- **sync-cache**: Degrade non-string and offset-less adapter timestamps
  ([`c9b7007`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c9b7007ec6cac883c2590a3452af0cb5addef845))

- **test**: Require a private database name
  ([`658d3a6`](https://github.com/marcinpsk/netbox-nso-plugin/commit/658d3a605bb4c63f24429011e3293a089174a4c2))

- **test**: Spawn the restart consumer under the standard settings
  ([`340c878`](https://github.com/marcinpsk/netbox-nso-plugin/commit/340c878e4f3ed3e221ef3e2d2ed150943acce428))

### Chores

- **ci**: Bump astral-sh/setup-uv in the actions group
  ([`f7a3ed2`](https://github.com/marcinpsk/netbox-nso-plugin/commit/f7a3ed2eaaaedb75b8b163ad6f40ea1173141f9b))

- **deps**: Bump jsdom from 26.1.0 to 30.0.1
  ([`3b712fd`](https://github.com/marcinpsk/netbox-nso-plugin/commit/3b712fdb8e51bbfd859f40bfccf285c9b2f77f00))

- **deps**: Bump vitest from 3.2.7 to 4.1.10
  ([`74a5d8a`](https://github.com/marcinpsk/netbox-nso-plugin/commit/74a5d8aba0a8c34336e1c599633c43b150a4dc61))

- **deps**: Update django requirement from <7.0,>=5.1 to >=6.1,<7.0
  ([`28e0866`](https://github.com/marcinpsk/netbox-nso-plugin/commit/28e0866c6a9299449fdaf5b13184fb1de447d2a9))

- **deps**: Update mkdocs requirement from <2,>=1 to >=1.6.1,<2
  ([`f3b26f9`](https://github.com/marcinpsk/netbox-nso-plugin/commit/f3b26f9f29d0bac30d623765c0c69249b83424d4))

- **deps**: Update pytest-cov requirement from >=6.0 to >=7.1.0
  ([`2addffb`](https://github.com/marcinpsk/netbox-nso-plugin/commit/2addffb569b4863d40b4c387733be64a585d3c41))

- **deps**: Update requests requirement from >=2.32 to >=2.34.2
  ([`0a619ae`](https://github.com/marcinpsk/netbox-nso-plugin/commit/0a619ae2f32b2165f0f59f34e50a824567228d59))

- **test**: Run pytest on capped xdist workers
  ([`5ed9927`](https://github.com/marcinpsk/netbox-nso-plugin/commit/5ed9927956f50882bb9342b7d5c2711057f1bbc8))

### Code Style

- Drop em-dashes from the text this branch added
  ([`9f4d5d4`](https://github.com/marcinpsk/netbox-nso-plugin/commit/9f4d5d42e2a52bde62c2efdd2ad7fe6976a997c6))

### Continuous Integration

- Bound the quick workflow jobs with a job timeout
  ([`69b7fc9`](https://github.com/marcinpsk/netbox-nso-plugin/commit/69b7fc9b236848945263f153ac52482c48e138f4))

- Give lint-format and js-test a read-only GITHUB_TOKEN
  ([`c87c629`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c87c6296d29bfb1d0b317cc81c8a0361e068b4df))

- **release**: Guard refs with expected tip lease
  ([`cceca5f`](https://github.com/marcinpsk/netbox-nso-plugin/commit/cceca5f92f753e21dbcfe8cff6ec13f2bd68ea3b))

- **release**: Skip a stale release trigger instead of resetting to it
  ([`542de23`](https://github.com/marcinpsk/netbox-nso-plugin/commit/542de23892b919f3d32398e23c84ac089ddd3d7f))

### Documentation

- **settlement**: State the stall bound in terms of feed entries
  ([`65dd1c8`](https://github.com/marcinpsk/netbox-nso-plugin/commit/65dd1c8a702d198fa8b3a539ea26bf59c113134e))

### Features

- **resync**: Report the arming a rejected push rolled back
  ([`65d5070`](https://github.com/marcinpsk/netbox-nso-plugin/commit/65d5070f8a86a3a12a51e6eba09b13861d447a55))

### Performance Improvements

- **reconcile**: Reuse Step 4's apply-job state in the static-route escalation
  ([`02dedcd`](https://github.com/marcinpsk/netbox-nso-plugin/commit/02dedcdc4290a17f964671495bff23ea717f7592))

- **views**: Join nso_instance on the onboarding dashboard's managed rows
  ([`e0eeac0`](https://github.com/marcinpsk/netbox-nso-plugin/commit/e0eeac03f6b3535f424d1d73ba407d45fcab5bb0))

### Testing

- **config**: Scope the concurrent-editor injections to the row under test
  ([`8308a31`](https://github.com/marcinpsk/netbox-nso-plugin/commit/8308a31f81249518c446003f2b8aa08e3f2132ec))

- **migrations**: Re-apply every leaf, not just the first
  ([`c2709c0`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c2709c0a101c17841d90bbbd64e8b955fab9c660))

- **reconcile**: Exercise the settlement window on a real transaction boundary
  ([`ff49962`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ff499621cdfa69008723ae0df4579263ecab85ab))

- **reconcile**: Patch the forced SNMP, logging and L2 SAP pushes in the apply pin
  ([`081beeb`](https://github.com/marcinpsk/netbox-nso-plugin/commit/081beeba1c702273326696393a6f1d20f8894ff3))

- **release**: Pin bare remote branch
  ([`3570b5d`](https://github.com/marcinpsk/netbox-nso-plugin/commit/3570b5dc247e042dc8249fc19b4b69fce0ca45d2))

- **review**: Close isolated settings coverage gaps
  ([`ca7a95e`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ca7a95e277a94d9396115382b8ea76948bafff29))

- **settlement**: Anchor the carrier barrier on the consumer entry point
  ([`3c33993`](https://github.com/marcinpsk/netbox-nso-plugin/commit/3c3399367864303946d2d3819cefbbcf73d49091))

- **signals**: Pin that a fail-closed rekey never reaches sync_notify
  ([`2f06b35`](https://github.com/marcinpsk/netbox-nso-plugin/commit/2f06b35bfdbcf0575b76dba619be832a56e8f99f))

- **static-route**: Inject the reclassification on the accept update
  ([`6cb5dce`](https://github.com/marcinpsk/netbox-nso-plugin/commit/6cb5dcec3b2fc180cdfe2f8738fbcb35e318fbb1))

- **static-route**: Share the P2/P6 fixtures and reset the coalescer in a finally
  ([`789e058`](https://github.com/marcinpsk/netbox-nso-plugin/commit/789e0581dc15b9f27b2e8505f4ee80d4109c6bbd))


## v0.2.0 (2026-08-10)

### Bug Fixes

- **apply**: Promote static routes only on an acknowledged stored count
  ([`4e80f37`](https://github.com/marcinpsk/netbox-nso-plugin/commit/4e80f372962840409d0fa6bc03c1228c253c100d))

- **reconcile**: Read nso_management defensively in the settle step
  ([`509fa10`](https://github.com/marcinpsk/netbox-nso-plugin/commit/509fa106bf7aef56c96e66d4c16f5fc48641dbe1))

- **static-route**: Accept only a real route count as a stored acknowledgement
  ([`4990b6d`](https://github.com/marcinpsk/netbox-nso-plugin/commit/4990b6d2baca70dad65dffc9f0c14e29bd260762))

### Chores

- **deps**: Watch the JS test harness with dependabot
  ([`166f7af`](https://github.com/marcinpsk/netbox-nso-plugin/commit/166f7afa7350bffb141a2e33e2189bc22c9a4f69))

### Continuous Integration

- **test**: Pin the matrix diagonally and honor DB_NAME in the CI configuration
  ([`8041a05`](https://github.com/marcinpsk/netbox-nso-plugin/commit/8041a057ed220536beab0cf5faf353ed2a847199))

### Features

- **jobs**: Report the settlement sweep's elapsed time in the tick summary
  ([`29b4714`](https://github.com/marcinpsk/netbox-nso-plugin/commit/29b4714c0252f3b0c515f422f8182450d1d7a89e))

### Performance Improvements

- **settlement**: Drop the redundant feed request and the unbounded reads
  ([`ac7b8c4`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ac7b8c4b4b50d52b72de393307fd59f3663b68f3))

### Refactoring

- **signals**: Attribute a static-route rejection with the push filter
  ([`ab6014f`](https://github.com/marcinpsk/netbox-nso-plugin/commit/ab6014f419e673d8eb03c3ee648860355b83dffb))

### Testing

- **apply**: Stop each patch on its own cleanup, and pin the stuck-row message
  ([`2e9f58e`](https://github.com/marcinpsk/netbox-nso-plugin/commit/2e9f58ea3d9b3daa8e43f4aa99ffb3ed1aacf365))

- **contract**: Restore all three settings entry states, not just the value
  ([`7cda4b5`](https://github.com/marcinpsk/netbox-nso-plugin/commit/7cda4b5a2a559788552839688d5c2a5c65bc8b7e))

- **contract**: Restore the process plugin config the live client replaces
  ([`72aa7c8`](https://github.com/marcinpsk/netbox-nso-plugin/commit/72aa7c89be5cbca1b4af71f991b87ee7bdfa7001))

- **migrations**: Report the pending migration instead of a raw SystemExit
  ([`f1ecdf3`](https://github.com/marcinpsk/netbox-nso-plugin/commit/f1ecdf3e7182e569c21b2bb64c43f81ea06ef212))

- **settlement**: 422 a jobs request with no device_id on either order
  ([`7a7dcc4`](https://github.com/marcinpsk/netbox-nso-plugin/commit/7a7dcc49d2a3de5fd471903242f0cca54d6a0905))

- **settlement**: Define the generation-clock helper once, in the shared base
  ([`1d72354`](https://github.com/marcinpsk/netbox-nso-plugin/commit/1d7235436bc3f0941fdc2008cb1d3211ed993661))

- **settlement**: Derive the protected settlement columns, and locate manage.py
  ([`fc35978`](https://github.com/marcinpsk/netbox-nso-plugin/commit/fc35978664552f07f2fd96f1634908d839594353))

- **settlement**: Fail a bounded thread join on its own terms
  ([`6006505`](https://github.com/marcinpsk/netbox-nso-plugin/commit/60065050194060735a76c1ffa7733bc5cc26ace5))

- **settlement**: Judge the adapter's callback on the test thread
  ([`c43c9bd`](https://github.com/marcinpsk/netbox-nso-plugin/commit/c43c9bd9f175a5441bfef6ad676f028a32aee790))

- **settlement**: Prove the mirror pass reached the failed-settlement row
  ([`45e4cd1`](https://github.com/marcinpsk/netbox-nso-plugin/commit/45e4cd1ad561262fce4f1bda867adea97c2c2648))


## [Unreleased]

### Added — read paths (NSO → NetBox)

- Core models: `NSOInstance`, `NSODeviceManagement` (managed scopes per device),
  plus `NSO*State` status overlays for every synced family, all driven by a
  unified status state machine (`unknown → imported → accepted → deploying →
  in_sync / apply_failed`, drift → `changed`, faults → `error`).
- Device **NSO tab**: counts-first category summaries with lazy row expansion,
  pagination + search per category, rendered from last-synced state for fast
  loads; one merged per-interface table (enabled / description / IPs / MTU /
  switchport) with per-cell Accept.
- Synced families: interface attributes + IPs + MTU (`mtu`/`ip-mtu`/`mpls-mtu`),
  VLAN database, L2 switchport, SVI/IRB, dot1q subinterfaces, L2 services
  (Nokia epipe/vpls SAPs), LACP/LAG bundles, IS-IS (instances, interfaces,
  levels, segment-routing, Flex-Algo), OSPF, BGP (peers, AFs, peer-group
  templates), route-policy objects, redistribution, static routes, BFD, SNMP
  (secret-safe: hash + vault refs only), logging hosts.
- Reconcilers materialise native NetBox/netbox-routing objects (interfaces,
  IPs, VLANs, ISIS/OSPF/BGP graph, route policies, static routes) and 3-way
  merge device vs NetBox edits without clobbering operator-owned rows.

### Added — write path (NetBox → device, via nso-adapter)

- **Accept → Apply** flow: Accept promotes an imported value to NetBox-owned
  intent (pushed to the adapter intent mirror); a single device **Apply**
  commits all pending scopes through the NSO `*-reconciler` services, with a
  two-panel preview (intent summary + native device diff per scope).
- Greenfield writes for operator-created objects: static routes, VLANs
  (shared-VLAN attach + rename propagation), route policies, OSPF/IS-IS
  interface enablement, IS-IS Flex-Algo, SVIs, subinterfaces, Nokia routed
  sub-interfaces (port binding emitted for never-imported interfaces).
- Inline operator edit on the tab (description, enabled, MTU) with
  clobber-safe value overlays.
- Intent **split-brain detection + one-click re-sync**: per-scope comparison
  of the adapter intent mirror vs NetBox-owned overlays (orphaned and
  partial/count-based), surfaced as a device-tab banner; re-sync re-pushes
  the owned snapshot and never touches the device.
- Drift banner + re-sync for orphaned adapter intent; value-aware drift
  display comparing live NetBox values against the device.
- **Intent-push rejections are recorded and shown.** A push the adapter refuses
  is still swallowed — an unreachable adapter must not raise into the operator's
  save — but the reason is now persisted per (device, scope) on
  `NSODeviceManagement` and rendered as a category banner, instead of living only
  in a log line under a green row. Static-route rows additionally show the apply's
  own per-route error or its `unproven` advisory, and an owned `apply_failed`
  static route no longer renders as "pending apply". Recording only: durable
  retry over the record is tracked separately.
- **Generation-correlated settlement for static routes.** A static-route overlay
  no longer settles on a scope-wide apply counter. Each push stamps the route with
  a plugin-global `intent_generation` and records the fingerprint the adapter
  echoes for it, and the overlay settles only when a per-route apply result names
  **both**. A result naming a generation the overlay has already moved past is
  simply not this row's result: it is skipped and the cursor advances. A result
  naming the **current** generation but a fingerprint this device is not waiting
  for is a disagreement about content, so it does not settle and it records why.
  `unproven` is neither a settle nor a failure: it is kept as an advisory on the row.
  - Results arrive over the adapter's **ordered settlement feed**
    (`GET /api/v1/jobs?order=asc&after_settle_seq=…`), walked under a durable
    per-device cursor on `NSODeviceManagement`. The cursor is keyed on
    *(store incarnation, adapter device id)* and both halves are compared on every
    read — the incarnation against the feed response's `X-Store-Incarnation` header,
    never against a cached mirror — so an adapter store rebuild or a device remap
    resets the cursor instead of silently skipping every settlement below it.
  - A result that cannot be decided (a lost PUT response whose expectation the
    adapter's read-back also fails to re-serve) stalls the device rather than being
    burned. The stall is bounded at **five** attempts, counted per stuck sequence
    and persisted on the row, so the count survives a worker restart; on the fifth
    the cursor advances past it with an error-level log.
  - Two independent clocks consume the feed: the device reconcile (the carrier,
    running ahead of the stuck-`deploying` backstop in the same invocation) and the
    five-minute `RefreshDeviceSyncCacheJob` maintenance tick. The tick runs
    plugin → adapter, so consumption survives a dead adapter → NetBox callback
    channel. A consumer failure stands the static-route backstop down for that
    invocation only, leaving the other scopes' settlement untouched.
  - `manage.py nso_consume_static_route_settlements` walks the feed by hand — the
    operator's drain tool, not the production path.
  - Rows owned before generations existed carry the sentinel `0` and can correlate
    with nothing. `manage.py nso_resync_static_route_intent` arms them in the same
    pass that backfills `route_id` into the adapter's store, and demotes a
    pre-existing `deploying` row to `accepted` so no result is owed for a
    generation that was never sent.
  - **Per-object static-route deletion authority is active end to end.** The intent
    outbox retains each removed route and its acknowledged identity until delivery.
    Static-route pushes carry the authority in `deleted_routes`, the adapter records a
    `delete_origin` tombstone, and its removal worker executes the networked retraction.
    A combined identity and membership edit settles only the retained device.

### Added — operations

- Device onboarding NetBox → NSO (create node, fetch host keys, unlock,
  sync-from) with NED picker and quick-manage from the NSO Devices dashboard.
- Adapter job orchestration from the tab: Sync, Detect drift, Test
  connection, Apply — with client-side job polling and status strip.
- REST API at `/api/plugins/nso/device-management/` consumed by the
  adapter's reconcile loop.
- Deployment-window tooling for adapter store restores:
  `nso_intent_deployment_gate` (`--prepare`/`--verify`/`--abort`) quiesces
  plugin-side writes behind a durable gate while a restore runs, with mutating
  HTTP requests answering 503 until the gate lifts, and `nso_intent_restore`
  rebuilds the outbox from the adapter's replayed receipts: it advances the
  push-seq and static-route pk namespaces past everything the store
  acknowledged, clears delivery lineage, and resolves open claims.

### Changed

- Per-interface scope cards consolidated into the single merged Interface
  table; category templates deduplicated into shared partials.

### Fixed (highlights)

- Owned overlays no longer stuck in `pending`/`deploying` (settle to
  `in_sync` after Apply; `apply_failed` wired).
- Reconcile no longer clobbers owned OSPF/IS-IS interface intent; stale
  overlay rows pruned across all FK reconcilers instead of raising false
  drift.
- Reconcile no longer restores a static route's superseded generation state.
  Its mirror refresh saves an explicit field allow-list, and it writes the
  overlay status only as a compare-and-set against the status it observed, so a
  reconcile that began before a concurrent writer's lock can no longer put back
  the generation, the expectation or the status that writer had just replaced.
- Route-policy Accept crash, VLAN rename surfacing as drift, switchport
  3-way merge seeding, per-scope apply-failure surfacing.
