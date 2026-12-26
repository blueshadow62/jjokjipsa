# coolmsg-todo 구현 계획 (Gemini 재설계안 / v3 제안)

- 작성일: 2026-12-21
- 기준 문서: [README.md](../README.md) (v2), [01_설계안_v1.html](01_설계안_v1.html) (v1)
- 목적: 기존 v2 계획의 실구현 단계 리스크를 보완하고, **ChatGPT · Claude · Gemini 3자 토론**을 거쳐 최종 구현안을 도출하기 위한 대안 설계

---

## 1. 기존 계획(v2) 진단

### 유지할 핵심 강점
- **징검다리 아키텍처**: Claude Duet · Meta Muse · 피클이 로컬 PC를 직접 읽지 못하므로 Google Calendar + Gmail을 공용 허브로 쓰는 방향은 타당함.
- **읽기 전용 원칙 & 2주 검토 모드**: 원본 쿨메신저 DB를 건드리지 않고, 초기 오탐을 걸러내는 안전장치가 잘 잡혀 있음.
- **전용 징검다리 구글 계정 분리**: 세 서비스가 개인 메일·일정 전체에 접근하는 리스크를 구조적으로 차단.

### 실구현 시 부딪힐 6가지 허점과 보완 방향

| # | 기존 v2의 허점 | 예상되는 실제 문제 | Gemini 안의 해법 |
|---|---|---|---|
| 1 | **594MB DB 매시간 통복사** | 하루 수 GB SSD 쓰기 부하 + 복사 중 쿨메신저 쓰기와 겹쳐 DB 손상 오류(`Torn Read`) 발생 가능 | `mtime`/크기 변경 감지 후 **SQLite Read-Only 직접 조회** 우선, 잠금 충돌 시에만 복사 Fallback |
| 2 | **Google OAuth 7일 만료 함정** | GCP 테스트 모드 OAuth는 Refresh Token이 7일마다 만료되어 무인 자동화가 매주 중단됨 | 캘린더는 **Service Account(캘린더 공유)** 우선, 메일은 **Gmail 앱 비밀번호 + SMTP** 사용 |
| 3 | **규칙 추출 vs 요약·마스킹 모순** | AI 없이 '한 줄 요약' 생성이 어렵고, 정규식만으로는 **한국인 학생 이름**을 안전하게 가릴 수 없음 | **3단계 프라이버시 모드** 도입 (기본값 `strict`: 본문 제외, 제목·기한·발신자만 전송) |
| 4 | **메일 발송 시점과 브리핑 불일치** | 퇴근 후 PC가 꺼져 있으면 다음 날 07~08시 아침 브리핑 전에 요약 메일이 도착하지 않음 | **평일 퇴근 전(예: 17:20 이후 첫 실행)** 1일 1통 발송 + 아침 출근 시 누락분 보완 |
| 5 | **초기 부트스트랩 & 특수 쪽지 누락** | 첫 실행 시 기존 28,152건 대량 처리 위험. `MessageType`(0·5·28) 및 `[수정]`·`[취소]` 쪽지 정책 없음 | 첫 실행 기준점(최근 3일 또는 현재 `MAX(MessageKey)`) 강제 + Phase 0 사전 검증 |
| 6 | **상태 관리·장애 감지 부재** | `state.json` 단독 사용 시 강제 종료 파손 위험. 무인 실행 실패를 몇 주간 모를 수 있음 | 경량 **`local_state.db`(SQLite)** + 연속 실패·스키마 변경 시 Windows 토스트 경고 |

---

## 2. 개선된 아키텍처

```mermaid
flowchart TD
    DB["쿨메신저 DB (.udb + -wal)<br/>594MB, 읽기 전용"] --> C["① collector.py<br/>변경 감지 → RO 조회 (실패 시 복사 Fallback)"]
    C --> E["② extractor.py + privacy.py<br/>한국어 날짜/기한 파싱 · 프라이버시 필터"]
    E --> S[("③ local_state.db<br/>커서 · 추출 이력 · 이벤트 매핑 · 발송 기록")]
    S -->|"검토 모드 OFF & 기한 있음"| GC["④ Google Calendar<br/>Service Account (전용 캘린더)"]
    S -->|"평일 17:20+ / 출근 보완 1일 1통"| GM["④ Gmail (SMTP + 앱 비밀번호)<br/>AI 브리핑 최적화 요약 메일"]
    GC & GM --> AI["Claude Duet · Meta Muse · 피클<br/>아침 브리핑"]
    S -.->|"연속 실패 / 스키마 변경 시"| W["⑤ Windows 토스트 경고 + 로그"]
```

---

## 3. 모듈별 상세 구현 계획

### Phase 0. 구현 전 읽기 전용 사전 검증 (필수 선행)
코드를 본격 작성하기 전에, 읽기 전용 일회성 점검 스크립트로 아래 4가지를 확정한다.
1. **`MessageType` 값(0, 5, 28 등) 분포 확인**: 메타데이터/건수 패턴만 확인하여 수집 제외 대상(회수 쪽지, 시스템 알림 등) 정의.
2. **`MessageKey` 특성 확인**: 정수 단조 증가 여부, 인덱스 유무(594MB DB에서 `WHERE MessageKey > ?` 조회 속도 확인).
3. **실행 중 Read-Only 동시 읽기 테스트**: 쿨메신저 실행 상태에서 Python `sqlite3` URI `mode=ro` 연결 및 쿼리 성공 여부 검증.
4. **학교 정보보안 지침 확인**: `strict` 모드(제목·기한·발신자만 외부 전송)가 보안 규정에 부합하는지 사용자 최종 확인.

---

### ① 수집기 (`collector.py`)
- **변경 감지(Fast-path)**: `.udb`와 `-wal`의 `(mtime, size)`를 `local_state.db`의 마지막 값과 비교해 변화가 없으면 즉시 종료(디스크/CPU 0).
- **조회 전략 (2단계)**:
  1. **1차 (기본)**: `sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)` + `PRAGMA query_only = ON`으로 `WHERE MessageKey > ? ORDER BY MessageKey ASC`만 조회.
  2. **2차 (Fallback)**: `OperationalError(locked/busy)` 발생 시에만 임시 폴더로 `.udb`와 `-wal`을 복사(`-shm`은 복사하지 않음)하여 읽고 즉시 임시 파일 삭제. 복사 중 불일치 오류 시 지수 백오프(1초, 3초)로 최대 2회 재시도.
- **스키마 가드**: 매 실행 시 `PRAGMA table_info(tbl_recv)`로 필수 열(`MessageKey`, `Title`, `MessageText`, `Sender`, `ReceiveDate`, `MessageType`) 존재 확인. 누락 시 즉시 중단 후 경고.
- **초기 부트스트랩**: `local_state.db`가 비어 있는 첫 실행 시, 28,152건을 소급 처리하지 않고 **현재 `MAX(MessageKey)`(또는 설정된 최근 N일, 기본 3일)**을 시작 커서로 기록.

---

### ② 추출기 & 프라이버시 필터 (`extractor.py`, `privacy.py`)
- **`ReceiveDate` 파서**: `2026/12/17 16:22:34 (목)`에서 요일 괄호 부분을 분리해 `YYYY/MM/DD HH:MM:SS`만 안전하게 파싱.
- **한국어 날짜·기한 추출 엔진**:
  - **기준 시점**: 모든 상대 날짜(`내일`, `모레`, `이번 주 금요일`, `다음 주 화요일`)는 **실행 시각이 아니라 `ReceiveDate` 기준**으로 계산.
  - **행사일 vs 마감일 구분**: 쪽지 내 문장 단위로 분리한 뒤, 기한 키워드(`까지`, `제출`, `회신`, `마감`, `입력`, `신청`, `협조`)와 **같은 문장 또는 가장 가까운 날짜**에 가중치를 부여해 마감일로 선정.
  - **연도 추론 및 요일 교차검증**: 연도 생략 시 `ReceiveDate` 기준 가장 가까운 미래 날짜로 추론. 요일이 함께 명시되어 있고 계산된 요일과 불일치하면 `needs_check = True` 플래그 부여.
  - **제외/부정 및 수정 패턴**: `해당 없음`, `제출하지 않으셔도`, `안내 완료` 등 부정 문맥 감점. `[수정]`, `[재안내]`, `[기한연장]` 접두사 감지 시 `is_update = True`로 표시하여 요약 메일에서 강조.
- **3단계 프라이버시 모드 (`config.json`에서 선택)**:
  - **`strict` (기본값, 강력 추천)**: 본문(`MessageText`)은 **로컬 기한 추출에만 쓰고 외부 전송 금지**. 외부에는 `[쪽지 제목 / 보낸 사람 / 추출된 마감일 / 마감 유형 태그]`만 전송 → 학생 이름·민감 정보 유출 원천 차단.
  - **`masked` (선택)**: 제목 + 마감 문장 1줄 발췌. 전화번호·이메일·학번·주민번호 정규식 마스킹 적용 (단, 한글 이름 미탐 가능성 존재).
  - **`local_ai` (향후 확장)**: 로컬 PC의 경량 LLM(예: Ollama)으로 외부 통신 없이 한 줄 요약 + 개체명(인명) 마스킹 수행.

---

### ③ 로컬 상태 저장소 (`state_db.py`)
`state.json` 대신 프로젝트 폴더 내 경량 SQLite(`local_state.db`)로 원자적 상태 관리:
- `sync_cursor`: 마지막 처리 `MessageKey`, 원본 DB `(mtime, size)`, 마지막 성공 시각, 연속 실패 횟수.
- `todos`: `message_key (PK)`, `receive_date`, `sender`, `title`, `due_date`, `due_confidence`, `is_update`, `needs_check`, `status` (`candidate` / `synced` / `ignored`), `calendar_event_id`, `digest_sent_at`.
- `digest_history`: `digest_date (PK)`, `sent_at`, `item_count`, `status`.

---

### ④ 외부 동기화 (`sync_google.py`)
- **무인 장기 실행 인증 설계**:
  - **Google Calendar**: 징검다리 전용 구글 계정에서 전용 캘린더(`쿨메신저 할 일`) 생성 → GCP **Service Account**에 해당 캘린더 '일정 변경 권한' 공유 → JSON 키로 토큰 만료 없이 영구 실행. *(불가 시 OAuth 프로덕션 전환으로 대체)*
  - **Gmail 요약 메일**: 징검다리 전용 구글 계정의 **2단계 인증 + 앱 비밀번호 + SMTP(`smtp.gmail.com:587`)**로 자기 자신에게 발송. OAuth 스코프 심사나 7일 만료 문제 원천 제거.
- **캘린더 등록 규칙**:
  - `review_mode = true` (초기 2주)일 때는 캘린더 등록을 건너뛰고 `local_state.db`에 `candidate`로만 기록.
  - `review_mode = false`일 때 종일 일정으로 등록하며, `extendedProperties.private.coolmsg_key = <MessageKey>`로 중복 등록 방지(멱등성).
- **요약 메일 발송 타이밍 & 포맷**:
  - **발송 시점**:
    1. **정기 발송**: 평일 `17:20` 이후 첫 실행 시 당일 신규 추출분 + 향후 7일 마감 예정 항목을 묶어 **1통 발송** → 다음 날 아침 07~08시 세 서비스 브리핑에 누락 없이 반영.
    2. **아침 보완 발송**: 전날 정기 발송이 안 된 경우(조퇴/외근으로 PC 조기 종료 등), 다음 날 아침 로그온 실행 시 1회 보완 발송.
  - **AI 브리핑 친화적 메일 포맷**:
    - 제목: `[쿨메신저 할일] 2026-12-21 | 마감임박 2 · 신규 3 (검토모드)`
    - 본문 섹션: `1) 오늘~내일 마감`, `2) 이번 주 마감`, `3) 기한 미상 / 확인 필요`, `4) 시스템 상태(정상 / 마지막 수집 시각)`.

---

### ⑤ 실행·스케줄링·모니터링 (`runner.py`)
- **단일 인스턴스 보장**: 실행 시 lock 파일(`coolmsg-todo.lock`) 생성으로 로그온·매시 스케줄 겹침 방지.
- **작업 스케줄러**:
  - 트리거 1: 사용자 로그온 시 (지연 1분, 쿨메신저 기동 대기)
  - 트리거 2: 매시 정각 반복
- **관찰성 & 장애 알림**:
  - `logs/coolmsg-todo.log` (RotatingFileHandler, 5MB × 3개 보관). 로그에도 쪽지 본문은 절대 기록하지 않음.
  - **연속 3회 실패** 또는 **DB 스키마 변경** 감지 시에만 Windows 토스트 알림으로 사용자에게 즉시 통보.

---

## 4. 제안 폴더 구조

```text
coolmsg-todo\
  src\
    collector.py       # ① 변경 감지 + RO 조회 / Fallback 복사
    extractor.py       # ② 날짜·기한어 파싱, 행사일/마감일 스코어링
    privacy.py         # ② strict / masked 프라이버시 필터
    state_db.py        # ③ local_state.db (SQLite) 관리
    sync_google.py     # ④ Calendar(Service Account) + Gmail(SMTP)
    notifier.py        # ⑤ 장애 전용 Windows 토스트 알림
    runner.py          # 전체 파이프라인 진입점 + 락파일 + 로깅
  tests\
    test_extractor.py  # 익명화 골든 테스트셋 기반 단위 테스트
    test_privacy.py    # 개인정보 마스킹/차단 테스트
  config.example.json  # 설정 템플릿
  config.json          # 실제 설정 (git 제외)
  local_state.db       # 실행 상태 DB (git 제외)
  secrets\             # 서비스 계정 키 / 앱 비밀번호 참조 (git 제외)
  logs\                # 회전 로그 (git 제외)
  docs\                # 설계 및 토론 문서
```

---

## 5. 단계별 구현 로드맵

| 단계 | 작업 내용 | 완료(검증) 기준 |
|---|---|---|
| **M0. 사전 검증** | `MessageType`·`MessageKey`·RO 동시 읽기 점검, 징검다리 구글 계정 & 보안 지침 확인 | 읽기 전용 점검 통과, 인증 방식 확정 |
| **M1. 로컬 코어** | `collector.py` + `extractor.py` + `privacy.py` + `state_db.py` + 단위 테스트 | 실제 DB(읽기 전용)로 최근 3일분 드라이런 성공, 테스트 100% 통과 |
| **M2. 외부 연동** | `sync_google.py`(SMTP + Calendar) + `runner.py` + 작업 스케줄러 등록 | 검토 모드로 요약 메일 수신 및 세 서비스(Duet·Muse·피클) 브리핑 인식 확인 |
| **M3. 2주 검토** | `review_mode = true`로 2주 실전 운용, 오탐/미탐 패턴 수집 및 규칙 보강 | 주요 업무 누락률·오탐률 허용 수준 도달 |
| **M4. 정식 전환** | `review_mode = false` 전환, 캘린더 자동 등록 활성화 | 중복 일정 없음, 1주일 무인 정상 동작 확인 |

---

## 6. 3자 토론(ChatGPT · Claude · Gemini) 핵심 쟁점 5가지

1. **DB 읽기 전략**: 594MB DB를 매시간 복사할 것인가(안전하지만 무겁고 Torn Read 위험), `mode=ro` 직접 조회 + 실패 시 복사 Fallback으로 갈 것인가?
2. **프라이버시 vs 정보량**: 외부 전송을 `strict`(제목+기한+발신자만)로 강제할 것인가, 본문 1문장 발췌+마스킹을 허용할 것인가, 아니면 로컬 소형 LLM(Ollama 등)을 도입할 것인가?
3. **Google 인증 장기 안정성**: Service Account(캘린더) + SMTP 앱 비밀번호(메일) 조합 vs 단일 OAuth(프로덕션 전환) 중 사용자 설정 난이도와 유지보수성 균형점은?
4. **요약 메일 발송 타이밍**: 퇴근 전(17:20) 1통 발송이 세 서비스의 다음 날 아침 브리핑에 최적인가, 아니면 실시간/누적 업데이트 방식(예: 캘린더 중심 + 필요 시 메일)이 더 나은가?
5. **상태 저장소**: `local_state.db`(SQLite)로 이력·매핑·검토 피드백을 관리할 것인가, 초기 구현 단순화를 위해 `state.json`으로 유지할 것인가?
