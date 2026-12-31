# Verification

The reviewed v0.6 archive with exact original source and generated schema inventory completed 340 tests in an isolated local test run. See `../V06-INDEPENDENT-REVIEW.md` and `../qa/native-schema-diagnostic/ALL-TESTS.txt` for the original recorded scope. The public release adds docs, CI configuration, license notices and media; it does not add production execution. Legacy manifests refer to the previous top-level README, preserved unchanged as `../README-pre-publication.md`.

The public walkthrough renders excerpts from an actual local CLI run, not a browser screen recording or real production session. The actual demo produces one blocked, one succeeded (fixture verification), one pending task and zero provider calls. JSON evidence is kept under `../proof/`. No external services were used. You can reproduce the result with the README quickstart.
