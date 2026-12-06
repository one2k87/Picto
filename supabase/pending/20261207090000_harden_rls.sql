-- 권한 구멍 막기 (2026-12-07, 코드리뷰 P0) — ⚠ 아직 적용 전(대기)
--
-- 이 파일은 일부러 supabase/migrations/ 가 아니라 supabase/pending/ 에 있다.
-- migrations/ 에 넣고 push 하면 「Supabase 스키마 자동 배포」가 바로 돌아 실제 DB 를 바꾼다.
-- DB 를 바꾸는 일은 사용자 확인 뒤에 한다. 적용하려면 이 파일을 migrations/ 로 옮겨 push 한다
-- (또는 Supabase 대시보드 SQL Editor 에 그대로 붙여 실행).
--
-- initial_schema 의 구멍 셋을 막는다. 전부 "조이는" 변경이라 기존 데이터는 바뀌지 않는다.
--   ① profiles: 본인 수정 정책이 role 변경을 막지 않았다 → 로그인한 사용자가 자기 role 을 'admin' 으로
--      바꾸면 is_admin() 이 참이 되어 남의 sites(워드프레스 앱 비밀번호 포함)를 전부 읽을 수 있었다.
--   ② start_trial(): security definer 인데 누구나 부를 수 있었다 → 결제 없이 체험을 켤 수 있었다.
--   ③ admin_stats 뷰: 뷰 주인 권한으로 돌아 RLS 를 건너뛰었다 → 로그인만 하면 전체 통계가 보였다.
-- 남은 것: sites.wp_app_password 는 아직 평문이다(암호화는 키 관리 방식을 정한 뒤 별도 작업).

-- ① role 은 본인이 바꿀 수 없다.
--    로그인 사용자(auth.uid() 있음)가 관리자가 아닌데 role 을 바꾸려 하면 막는다.
--    SQL 편집기·service_role(서버)처럼 auth.uid() 가 없는 경로는 그대로 둔다 — 최초 관리자 지정이 여기로 들어온다.
create or replace function public.profiles_lock_role()
returns trigger language plpgsql security definer set search_path = public as $$
begin
  if new.role is distinct from old.role
     and auth.uid() is not null
     and not public.is_admin() then
    raise exception 'role 은 본인이 바꿀 수 없습니다';
  end if;
  return new;
end; $$;

drop trigger if exists profiles_lock_role on public.profiles;
create trigger profiles_lock_role
  before update on public.profiles
  for each row execute function public.profiles_lock_role();

-- 정책에도 본인 행만 남도록 with check 를 단다(다른 사람 id 로 바꿔치기 방지).
drop policy if exists "own update profiles" on public.profiles;
create policy "own update profiles" on public.profiles
  for update using (id = auth.uid()) with check (id = auth.uid());

-- ② 체험 시작은 서버(service_role)만 부른다.
revoke all on function public.start_trial(uuid, text) from public;
revoke all on function public.start_trial(uuid, text) from anon, authenticated;
grant execute on function public.start_trial(uuid, text) to service_role;

-- ③ 통계 뷰는 보는 사람의 권한으로 돈다(RLS 적용). 관리자는 정책상 전체가 보이고, 일반 사용자는 자기 행만 센다.
alter view public.admin_stats set (security_invoker = true);
revoke all on public.admin_stats from anon;
