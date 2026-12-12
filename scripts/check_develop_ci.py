"""Allow promotion only with a successful full push run on the PR head."""
import json
import subprocess
import sys

REQUIRED = {
    'Full frontend build and tests',
    'Full backend checks and migrations',
    'Backend full suite (no new failures)',
    'MySQL migrations and concurrent business flows',
}


def api(path):
    return json.loads(subprocess.check_output(['gh', 'api', path]))


def verify(repo, sha):
    actions = f'repos/{repo}/actions'
    # 不按 success 筛选。最新一次仍在跑或已失败时，旧绿灯不能放行。
    runs = api(f'{actions}/workflows/ci.yml/runs?branch=develop&event=push&head_sha={sha}&per_page=1')
    if not runs['workflow_runs']:
        raise ValueError('未找到该提交推送到 develop 后的 CI')
    run = runs['workflow_runs'][0]
    if (run['head_sha'], run['head_branch'], run['event']) != (sha, 'develop', 'push'):
        raise ValueError('CI 的提交、分支或触发方式不符')
    if run['status'] != 'completed' or run['conclusion'] != 'success':
        raise ValueError(f"该提交的完整回归尚未通过，请通过后重跑本检查。{run['html_url']}")

    jobs = api(f"{actions}/runs/{run['id']}/jobs?filter=latest&per_page=100")['jobs']
    passed = {job['name'] for job in jobs
              if job['head_sha'] == sha and job['conclusion'] == 'success'}
    missing = REQUIRED - passed
    if missing:
        raise ValueError('缺少成功记录：' + '、'.join(sorted(missing)))
    return run['html_url']


if __name__ == '__main__':
    try:
        print(verify(*sys.argv[1:]))
    except ValueError as error:
        sys.exit(str(error))
