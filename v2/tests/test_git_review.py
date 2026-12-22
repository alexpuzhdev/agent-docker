import http.server
import json
import ssl
import sys
import threading
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_git_projects as stand
from fake_forge import TestAuthority


class ReviewEndpoint(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args: object) -> None:
        pass

    def do_GET(self) -> None:
        url = urlsplit(self.path)
        self.server.calls.append((url.path, parse_qs(url.query), self.headers))
        body = json.dumps(self.server.responses.get(url.path, [])).encode()
        self.send_response(self.server.code)
        self.send_header('Location', '/redirect')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class ReviewTest(stand.ProjectsStand):
    def setUp(self) -> None:
        super().setUp()
        self.add_two_projects()
        authority = TestAuthority(self.work / 'ca', 'review')
        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), ReviewEndpoint)
        self.addCleanup(self.server.server_close)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(authority.cert_path, authority.key_path)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.server.calls = []
        self.server.code = 200
        self.server.responses = {
            '/repos/owner/alpha/pulls': [{'number': 8, 'state': 'open', 'title': 'private'}],
            '/repos/owner/alpha/actions/runs': {'workflow_runs': [{'id': 42, 'conclusion': 'success'}]},
            '/api/v4/projects/group%2Fsub%2Fbeta/merge_requests': [{'iid': 4, 'state': 'opened'}],
            '/api/v4/projects/group%2Fsub%2Fbeta/pipelines': [{'id': 57, 'status': 'failed'}],
        }
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        script = self.project / 'v2/host/git_review.py'
        script.write_text(script.read_text().replace(
            "'https://api.github.com' if self.github else project.origin",
            repr(f'https://localhost:{self.server.server_port}')))
        self.set_ca('p1', authority.ca_pem)
        self.set_ca('p2', authority.ca_pem)

    def test_status_uses_separate_credentials_and_guest_branch(self) -> None:
        gh = self.settings('review', 'p1', 'work')
        gl = self.settings('review', 'p2', 'work')
        self.assertEqual(gh.stdout.strip(), 'p1 / work   PR #8 open   CI #42 success')
        self.assertEqual(gl.stdout.strip(), 'p2 / work   MR #4 opened   CI #57 failed')
        calls = self.server.calls
        self.assertEqual(calls[0][1]['head'], ['owner:agent/task'])
        self.assertEqual(calls[1][1]['branch'], ['agent/task'])
        self.assertEqual(calls[2][1]['source_branch'], ['agent/task'])
        self.assertEqual(calls[3][1]['ref'], ['agent/task'])
        for _, _, headers in calls[:2]:
            self.assertEqual(headers['Authorization'], 'Bearer ' + stand.GITHUB_TOKEN)
            self.assertIsNone(headers['PRIVATE-TOKEN'])
        for _, _, headers in calls[2:]:
            self.assertEqual(headers['PRIVATE-TOKEN'], stand.GITLAB_TOKEN)
            self.assertIsNone(headers['Authorization'])

    def test_no_redirect_or_unknown_branch_or_raw_response(self) -> None:
        refused = self.settings('review', 'p1', 'hidden', check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual(self.server.calls, [])
        self.server.code = 302
        redirect = self.settings('review', 'p2', 'work', check=False)
        self.assertNotEqual(redirect.returncode, 0)
        self.assertEqual(len(self.server.calls), 1)
        self.server.code = 200
        self.server.responses['/repos/owner/alpha/pulls'] = [{'number': 1, 'state': stand.GITHUB_TOKEN}]
        self.assertNotEqual(self.settings('review', 'p1', 'work', check=False).returncode, 0)
