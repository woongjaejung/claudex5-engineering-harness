# Claudex5 보안 기능 검증 기록

2026년 12월 4일, `codex/security-phase1` 작업 사본에서 확인했다. 기준 커밋은 `d09f0b4`이며 아래 결과에는 커밋 전 변경이 포함된다. [전체 흐름을 그림으로 보기](security-controls-ko.html)

## 확인한 동작

- 권한을 입증할 수 없는 Codex 실행은 자식 프로세스를 시작하기 전에 차단됐다. 필수 검토는 대기 상태로 남는다. 실제 계정 인증은 모의 응답으로 대체했다.
- 임시 파일에서 이동·이름 변경·삭제·덮어쓰기를 수행했다. 승인 취소·만료·재사용, 승인 중 원본 교체, 승인 이후 디스크 오류를 각각 확인했다. 네이티브 승인 응답은 모의 입력이었다.
- 두 임시 프로젝트에서 같은 세션 식별자 사용을 시도하고, 프로젝트 디렉터리를 교체한 경우도 확인했다. 기본 조회·기록·복구·정리가 프로젝트 경계를 지켰다. 기본 범위로 연 웹 화면에서 ‘All sessions’를 선택해도 다른 프로젝트의 세션은 나타나지 않았다.
- 자유 입력 제목과 설명을 새 그래프 기록에서 제외했다. 이전 버전 기록은 전체 프로젝트 조회에서만 읽을 수 있다. 표시 설정, 실행 기록, 승인 결과의 보존 방식은 [보안 정책](../SECURITY.md#preferences-project-scope-and-session-state)에 정리했다.
- 기존 직접 실행 역할 설정을 보존했다. 계획 검토의 `max`와 Spark의 `medium`을 기준으로 직접 실행 역할 테스트와 표시 정보를 맞췄다. 제어된 Codex 실행에는 독립된 권한 정책이 적용된다.

## macOS 검사

임시 홈과 상태 디렉터리에서 Python 3.11로 실행했다. 설치 검사는 임시 계정 설정과 테스트용 Claude·Codex 실행 파일을 사용했다. 종료 코드 0은 해당 명령이 성공했다는 뜻이다.

| 명령 | 종료 코드 | 관찰 결과 |
| --- | --- | --- |
| `python3 -m unittest discover -s tests -v` | 0 | 253개 모두 통과 |
| `bash tests/test_install.sh` | 0 | 임시 홈 설치·재설치·제거·복구 통과 |
| `bash tests/test_bootstrap.sh` | 0 | 시스템 준비 모의 검사 통과 |
| `bash tests/test_verify.sh` | 0 | 합성 자격증명과 그래프 비공개 권한 검사 통과 |
| `bash tests/test_common.sh` | 0 | 공통 셸 함수 검사 통과 |
| `./verify.sh --secrets-only --repo .` | 0 | 게시 후보 파일 검사 통과 |
| `node --check scripts/live_graph/assets/app.mjs` | 0 | 대시보드 자바스크립트 구문 통과 |
| `git diff --check` | 0 | 추적 중인 변경의 공백 검사 통과 |
| `ty check <변경한 파이썬 파일 28개> --output-format concise` | 1 | 기존 오류 110건, 경고 0건. 기준 파일에는 오류 130건. 파일별 진단 메시지를 비교해 새 오류 0건을 확인 |
| `ty check <새 파이썬 파일 14개> --output-format concise` | 0 | 오류·경고 0건 |
| `claude/hooks/claudex5-live-graph.py --self-test` | 0 | macOS 시스템 Python 3.9로 합성 세션 시작 입력을 처리하고 프로젝트 귀속 파일을 생성 |

각 셸 파일을 개별적으로 검사한 명령도 종료 코드 0이었다.

```bash
for f in install.sh link.sh verify.sh uninstall.sh bootstrap-system.sh scripts/common.sh project-template/scripts/*.sh bin/claudex5 tests/*.sh; do
  bash -n "$f" || exit 1
done
```

<details>
<summary>타입 검사에 사용한 파일과 명령</summary>

```bash
~/.local/bin/ty check \
  scripts/approved_files.py scripts/display_preferences.py scripts/execution_env.py \
  scripts/file_approval.py scripts/file_command.py scripts/live_graph/model.py \
  scripts/live_graph/record.py scripts/live_graph/sessions.py scripts/live_graph/store.py \
  scripts/live_graph/web.py scripts/live_graph_cli.py scripts/role_policy.py scripts/spark_probe.py \
  tests/test_approved_files.py tests/test_display_preferences.py tests/test_execution_env.py \
  tests/test_file_approval.py tests/test_file_command.py tests/test_live_graph_cli.py \
  tests/test_live_graph_isolation.py tests/test_live_graph_model.py tests/test_live_graph_record.py \
  tests/test_live_graph_store.py tests/test_live_graph_web.py tests/test_merge_config.py \
  tests/test_role_policy.py tests/test_spark_probe.py tests/test_state_paths.py \
  --output-format concise

~/.local/bin/ty check \
  scripts/approved_files.py scripts/display_preferences.py scripts/execution_env.py \
  scripts/file_approval.py scripts/file_command.py scripts/role_policy.py \
  tests/test_approved_files.py tests/test_display_preferences.py tests/test_execution_env.py \
  tests/test_file_approval.py tests/test_file_command.py tests/test_live_graph_isolation.py \
  tests/test_role_policy.py tests/test_state_paths.py \
  --output-format concise
```

</details>

## Linux와 화면 검사

로컬에 있던 `python:3.11-slim` 이미지에 작업 사본을 읽기 전용으로 연결했다. 네트워크를 끄고 쓰기 가능한 임시 디렉터리에 합성 파일을 만들었다. 아래 명령은 모두 종료 코드 0이었다.

```bash
python -m unittest -v tests.test_approved_files tests.test_file_approval tests.test_file_command tests.test_role_policy tests.test_execution_env tests.test_display_preferences
python -m unittest -v tests.test_live_graph_cli tests.test_live_graph_isolation tests.test_live_graph_model tests.test_live_graph_record tests.test_live_graph_sessions tests.test_live_graph_store tests.test_live_graph_terminal tests.test_live_graph_web tests.test_state_paths
```

첫 번째 검사 61개와 두 번째 검사 119개가 통과했다. Linux 파일 작업 엔진 검사는 모의 승인을 사용했다. 실제 사용자용 파일 승인 명령은 macOS의 로컬 대화상자를 요구한다.

HTML 문서는 1440 × 1000 및 390 × 844 화면에서 열어 가로 넘침이 없는지 확인했다. ‘승인 확인’을 클릭하면 해당 단계가 확대되고 닫으면 본문으로 돌아왔다. 실제 macOS 대화상자에서 사람의 최종 클릭, 외부 서비스 로그인, 실제 모델 실행, 원격 자동 검증 서비스는 이번 확인 범위 밖이다.
