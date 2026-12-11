# Paperdana Addon Catalog

Paperdana 공식·파트너·커뮤니티 애드온 카탈로그 단일 진실원(`sources.json`)과 자동 생성 인덱스(`catalog-index.json`) 저장소입니다.

## 티어 구분
- `official`: `the-papercompany/*` 공식 저장소 (`author`: `페이퍼컴퍼니` 또는 `PaperCompany`)
- `partner`: `verified_author` 검증을 거친 2nd-party 저장소
- `community`: 외부 개발자가 PR로 등록하는 3rd-party 저장소

## 파일 구성
- `sources.json`: 카탈로그 등록 애드온 목록 (PR 시 `.github/workflows/validate-pr.yml`로 스키마·보안 규칙 검증)
- `scripts/build_index.py`: 각 저장소의 GitHub Releases를 수집·검증하여 `catalog-index.json` 생성
- `catalog-index.json`: Paperdana 앱이 조회하는 중앙 카탈로그 인덱스 (GitHub Actions 자동 갱신)
