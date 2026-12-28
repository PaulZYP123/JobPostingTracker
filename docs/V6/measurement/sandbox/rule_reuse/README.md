# LLM-free rule hit rate

In test_rules a hit requires complete extraction of both fixture jobs with zero generator calls. Divide hits by all eight crawls of a site with a saved rule. The crawler, verifier and PostgreSQL rule store are real. HTTP and the generator use deterministic replies.

Six crawls reused a rule (75%). The selector changed on crawls 3 and 6. Each change triggered exactly one repair, followed by two hits. The most useful signal here is recovery on the very next crawl. Repeated generator calls for an unchanged layout would warrant checking rule persistence or validation. The chosen layout changes determine this sample's miss frequency. Cold discovery and model quality are outside scope.

[Per-crawl versions and calls](results.json)
