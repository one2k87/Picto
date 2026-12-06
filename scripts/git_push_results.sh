#!/usr/bin/env bash
# 결과 파일을 커밋해 올린다 (2026-12-07 신설, 코드리뷰 P0).
#
# 왜: 워크플로 열 곳이 저마다 `git add … || true; git commit; git push || true` 를 들고 있었다.
#     그 사이 다른 워크플로가 먼저 올리면 push 가 거절되는데 `|| true` 가 삼켜서, 실행은 초록인데
#     결과 파일이 사라졌다(11/23 키워드 감사·네이버 신호에서 실측). 이제 한 곳에서 처리한다.
#       · 없는 파일은 건너뛴다(하나 없다고 전부 실패하지 않게)
#       · 다른 커밋이 먼저 올라갔으면 그 위에 얹어 다시 올린다(최대 4번)
#       · 끝내 못 올리면 **실패로 끝낸다** — 조용히 사라지는 것보다 빨간 불이 낫다
#       · config.json 등 비밀이 들어가는 파일은 어떤 경우에도 담지 않는다
#
# 쓰는 법: bash scripts/git_push_results.sh "커밋 메시지" 파일1 파일2 …
set -u
msg="${1:-결과 갱신}"; shift || true

git config user.name  "picto-bot"
git config user.email "picto-bot@users.noreply.github.com"

for f in "$@"; do
  case "$f" in
    config.json|service_account.json|*.env|.env*) echo "::warning::$f 는 커밋 대상이 아닙니다 — 건너뜀"; continue ;;
  esac
  [ -e "$f" ] && git add -- "$f"
done
# 혹시라도 담겼으면 뺀다(시크릿이 들어 있는 실행 중 설정 파일)
git reset -q -- config.json service_account.json 2>/dev/null || true

if git diff --cached --quiet; then
  echo "바뀐 결과가 없습니다 — 올릴 것이 없음"
  exit 0
fi
git commit -q -m "$msg"

branch="$(git rev-parse --abbrev-ref HEAD)"
[ "$branch" = "HEAD" ] && branch="${GITHUB_REF_NAME:-main}"

for i in 1 2 3 4; do
  # -X theirs: 같은 결과 파일을 다른 실행이 먼저 고쳤으면 이번 실행의 결과를 남긴다(결과 파일은 최신이 정답).
  if git pull --rebase --autostash -X theirs -q origin "$branch" && git push -q origin "HEAD:$branch"; then
    echo "결과를 올렸습니다(${i}번째 시도)"
    exit 0
  fi
  echo "::warning::결과 올리기 실패(${i}/4) — 잠시 뒤 다시 시도"
  git rebase --abort 2>/dev/null || true
  sleep $((i * 8))
done
echo "::error::결과를 올리지 못했습니다(충돌 또는 권한). 이 실행의 결과 파일은 레포에 없습니다."
exit 1
