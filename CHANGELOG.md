# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] - 2026-12-26

### Added
- Initial repository structure, CI workflow, and packaging metadata for `paperless-ngx-mineru-cloud-plugin`.
- Core plugin modules (`config`, `errors`, `client`, `result_parser`, `textlayer`, `parser`) implementing Paperless-ngx 3.x `ParserProtocol` with MinerU Precision (`/api/v4`) and token-free Flash (`/api/v1/agent`) support.
- Offline unit test suite using `pytest` and `respx`.
