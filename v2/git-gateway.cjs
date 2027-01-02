const fs = require('node:fs');
const net = require('node:net');
const path = require('node:path');
const { createHash } = require('node:crypto');
const { execFile, spawn } = require('node:child_process');
const { promisify } = require('node:util');
const execute = promisify(execFile);

const gitHost = 'git.agent-docker.test';
const configPath = '/config/git/repository.json';
const mirrorRoot = '/mirror';
const mirrorScript = path.join(__dirname, 'git-mirror.py');
const maxRequestBytes = 256 * 1024 * 1024;
const providers = {
    github: {
        field: 'repository',
        suffix: /\.git$/,
        repository: /^[a-zA-Z0-9][a-zA-Z0-9-]{0,38}\/[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}$/,
        token: /^[a-zA-Z0-9_-]{10,512}$/,
    },
    gitlab: {
        field: 'project',
        suffix: /\.(?:git|atom)$/,
        repository: /^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,254}(?:\/[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,254}){1,19}$/,
        token: /^[a-zA-Z0-9_.-]{10,512}$/,
    },
};
const github = 'https://github.com';
const originPattern = /^https:\/\/(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?(?::(?:[1-9][0-9]{0,3}|[1-5][0-9]{4}|6[0-4][0-9]{3}|65[0-4][0-9]{2}|655[0-2][0-9]|6553[0-5]))?(?:\/[a-zA-Z0-9_~-][a-zA-Z0-9_.~-]*)*$/;
function githubHost(origin) {
    const host = origin.slice('https://'.length).split('/', 1)[0].split(':', 1)[0];
    return host === 'github.com' || host.endsWith('.github.com');
}
// Гость обращается к проекту по нейтральному алиасу: /<алиас>.git. Прежний
// адрес /project.git — это алиас project. Настоящие адреса, провайдеры и
// токены шлюзу в режиме зеркал хоста не передаются вовсе.
const legacyAlias = 'project';
const aliasPattern = /^[a-z](?:[a-z0-9-]{0,30}[a-z0-9])?$/;
const storePattern = /^[0-9a-f]{16}$/;
const maxProjects = 16;
const routePattern = /^\/([a-z0-9-]{1,32})\.git\/(?:info\/refs\?service=(git-upload-pack|git-receive-pack)|(git-upload-pack|git-receive-pack))$/;

function routeOf(method, url) {
    const match = routePattern.exec(url);
    if (!match || !aliasPattern.test(match[1])) return null;
    const alias = match[1];
    if (method === 'GET' && match[2]) {
        return { alias, pathInfo: '/clean.git/info/refs', query: 'service=' + match[2], operation: match[2] };
    }
    if (method === 'POST' && match[3]) {
        return {
            alias, pathInfo: '/clean.git/' + match[3], query: '',
            requestType: 'application/x-' + match[3] + '-request', operation: match[3],
        };
    }
    return null;
}

// readManifest читает публичный манифест проектов хоста. null — манифеста
// нет и действует прежний режим с одним зеркалом; исключение — манифест
// повреждён, и шлюз не выдаёт ничего.
function readManifest(publishedRoot) {
    let text;
    try {
        text = fs.readFileSync(path.join(publishedRoot, 'projects.json'), 'utf8');
    } catch (error) {
        if (error.code === 'ENOENT') return null;
        throw error;
    }
    const manifest = JSON.parse(text);
    if (manifest === null || typeof manifest !== 'object' || manifest.version !== 1 ||
        manifest.projects === null || typeof manifest.projects !== 'object' || Array.isArray(manifest.projects) ||
        Object.keys(manifest.projects).length > maxProjects) {
        throw new Error('Некорректный манифест проектов.');
    }
    const projects = new Map();
    for (const [alias, entry] of Object.entries(manifest.projects)) {
        const checked = typeof entry?.store === 'string' && entry.store.startsWith('checked-');
        const store = checked ? entry.store.slice(8) : entry?.store;
        const proof = entry?.projection;
        if (!aliasPattern.test(alias) || entry === null || typeof entry !== 'object' ||
            typeof store !== 'string' || !storePattern.test(store) || typeof entry.write !== 'boolean' ||
            checked !== Object.hasOwn(entry, 'projection') ||
            (checked && (typeof proof?.generation !== 'string' || !/^view-[a-zA-Z0-9]{10}$/.test(proof.generation) ||
                typeof proof.refsSha256 !== 'string' || !/^[0-9a-f]{64}$/.test(proof.refsSha256)))) {
            throw new Error('Некорректный манифест проектов.');
        }
        projects.set(alias, { store, proof, write: entry.write, access: entry.access, dedicated: entry.dedicated === true });
    }
    return projects;
}

// publishedTarget находит опубликованное хранилище алиаса. undefined —
// алиас не выдаётся; гость не отличает неизвестный алиас от снятого.
function publishedTarget(publishedRoot, alias) {
    const projects = readManifest(publishedRoot);
    if (projects === null) {
        return alias === legacyAlias ? { root: publishedRoot, write: true, project: '' } : undefined;
    }
    const entry = projects.get(alias);
    if (!entry) return undefined;
    return { ...entry, root: path.join(publishedRoot, 'projects', entry.store), project: alias };
}

// Имя ветки upstream: тот же шаблон, что UPSTREAM_BRANCH в git-mirror.py.
const branchPattern = /^(?!.*\.\.)(?!.*\.lock(?:\/|$))(?:[a-zA-Z0-9](?:[a-zA-Z0-9_.-]*[a-zA-Z0-9_-])?\/)*[a-zA-Z0-9](?:[a-zA-Z0-9_.-]*[a-zA-Z0-9_-])?$/;

function isWritableBranch(branch) {
    return typeof branch === 'string' && branch.length <= 120 &&
        branch !== 'main' && branch !== 'master' &&
        branchPattern.test(branch);
}

function readBranches(config) {
    const branches = config.readBranches === undefined ? {} : config.readBranches;
    if (branches === null || typeof branches !== 'object' || Array.isArray(branches)) {
        throw new Error('Некорректная конфигурация веток чтения.');
    }
    for (const [alias, branch] of Object.entries(branches)) {
        if (!/^[a-z][a-z0-9-]{0,31}$/.test(alias) || ['main', 'work'].includes(alias) ||
            typeof branch !== 'string' || branch.length > 120 ||
            !branchPattern.test(branch)) {
            throw new Error('Некорректная конфигурация веток чтения.');
        }
    }
    return Object.entries(branches).sort(([a], [b]) => (a < b ? -1 : Number(a > b)));
}

function readRepository(path) {
    const config = JSON.parse(fs.readFileSync(path, 'utf8'));
    if (typeof config !== 'object' || config === null || Array.isArray(config) || 'projectionGate' in config) {
        throw new Error('Некорректная конфигурация Git-шлюза.');
    }
    const provider = config.provider === undefined ? 'github' : config.provider;
    const origin = config.origin === undefined && provider === 'github' ? github : config.origin;
    const rules = typeof provider === 'string' && Object.hasOwn(providers, provider) ? providers[provider] : undefined;
    const repository = rules ? config[rules.field] : undefined;
    const foreign = rules ? ['repository', 'project'].filter(field => field !== rules.field && field in config) : [];
    if (!rules || foreign.length || typeof repository !== 'string' || repository.length > 1024 ||
        !rules.repository.test(repository) || rules.suffix.test(repository) ||
        typeof config.write !== 'boolean' || typeof config.token !== 'string' || !rules.token.test(config.token) ||
        typeof origin !== 'string' || origin.length > 512 || !originPattern.test(origin) ||
        (provider === 'github') !== (origin === github) || (provider !== 'github' && githubHost(origin))) {
        throw new Error('Некорректная конфигурация Git-шлюза.');
    }
    return { ...config, provider, origin, repository, branches: readBranches(config) };
}

function mirrorEnvironment(root) {
    const environment = {
        PATH: process.env.PATH, HOME: root, GIT_CONFIG_NOSYSTEM: '1', GIT_CONFIG_GLOBAL: '/dev/null',
    };
    for (const [name, value] of Object.entries(process.env)) {
        if (name.startsWith('GIT_MIRROR_')) environment[name] = value;
    }
    return environment;
}

function locate(root, command) {
    return new Promise(resolve => {
        execFile('python3', [mirrorScript, command], { env: mirrorEnvironment(root), timeout: 300000 },
            (error, stdout) => {
                const location = String(stdout).trim();
                resolve(!error && /^mirrors\/[0-9a-f]{64}$/.test(location) ? location : null);
            });
    });
}

function respond(backend, outgoing, stop) {
    let header = Buffer.alloc(0);
    const receive = chunk => {
        header = Buffer.concat([header, chunk]);
        const separator = header.indexOf('\r\n\r\n');
        if (separator < 0) {
            if (header.length > 65536) stop();
            return;
        }
        backend.stdout.removeListener('data', receive);
        let status = 200;
        let type;
        for (const line of header.subarray(0, separator).toString('latin1').split('\r\n')) {
            const index = line.indexOf(':');
            const name = line.slice(0, index).trim().toLowerCase();
            const value = line.slice(index + 1).trim();
            if (name === 'status') status = Number.parseInt(value, 10) || 502;
            if (name === 'content-type') type = value;
        }
        outgoing.writeHead(status, {
            ...(type ? { 'Content-Type': type } : {}),
            'Cache-Control': 'no-store',
        });
        outgoing.write(header.subarray(separator + 4));
        backend.stdout.pipe(outgoing);
    };
    backend.stdout.on('data', receive);
    backend.on('close', () => {
        if (!outgoing.headersSent) outgoing.writeHead(502).end();
    });
}

function publishedGeneration(root) {
    try {
        const generation = fs.readFileSync(path.join(root, 'current'), 'utf8').trim();
        return /^view-[a-zA-Z0-9]{10}$/.test(generation) ? generation : null;
    } catch {
        return null;
    }
}

async function publishAvailable(socketPath, probe = 'ping') {
    if (!socketPath) return false;
    return new Promise(resolve => {
        const client = net.createConnection(socketPath);
        const timer = setTimeout(() => finish(false), probe === 'ping' ? 1000 : 20000);
        function finish(ready) {
            clearTimeout(timer);
            client.destroy();
            resolve(ready);
        }
        let reply = '';
        client.on('data', chunk => {
            reply += chunk.toString('latin1');
            if (!'ready\n'.startsWith(reply)) finish(false);
            else if (reply === 'ready\n') finish(true);
        });
        client.once('error', () => finish(false));
        client.once('close', () => finish(false));
        client.once('connect', () => client.write(probe + '\n'));
    }).catch(() => false);
}

function projectionProbe(alias, entry) {
    // Сверяется с приватным каталогом. В проверку входят также возможности,
    // которые сообщает гостю /atrice/capabilities.
    const { generation, refsSha256 } = entry.proof;
    const { base, read, write, taskBranch, workspace } = entry.access;
    const data = [alias, entry.store, generation, refsSha256, entry.write, entry.dedicated,
        base, read, write, taskBranch, workspace];
    return 'projection-access ' + alias + ' ' + generation + ' ' +
        createHash('sha256').update(JSON.stringify(data)).digest('hex');
}

function projectionMatches(root, view, proof) {
    try {
        if (!fs.lstatSync(path.join(root, '.projection-required')).isFile() || !proof) return false;
    } catch (error) {
        if (error.code !== 'ENOENT' || proof) throw error;
    }
    try {
        const mark = fs.readFileSync(path.join(root, view, '.projection-required'), 'ascii');
        return proof?.generation === view && mark === proof.refsSha256 + '\n';
    } catch (error) {
        if (error.code === 'ENOENT' && !proof) return true;
        throw error;
    }
}

async function serveCapabilities(root, socket, outgoing) {
    try {
        const ready = await publishAvailable(socket);
        const manifest = readManifest(root);
        if (!manifest) return outgoing.writeHead(404).end();
        const projects = [];
        for (const [alias, entry] of manifest) {
            const store = path.join(root, 'projects', entry.store);
            const view = publishedGeneration(store);
            if (view && !projectionMatches(store, view, entry.proof)) continue;
            if (entry.proof && (!ready || !view || !await publishAvailable(socket, projectionProbe(alias, entry)) ||
                publishedGeneration(store) !== view)) continue;
            const { base, read, write, taskBranch, workspace } = entry.access;
            const valid = value => typeof value === 'string' && value.length <= 120 && branchPattern.test(value);
            const patterns = list => Array.isArray(list) && list.length <= 64 &&
                list.every(value => typeof value === 'string' && valid(value.replace(/\/\*$/, '')));
            if (!valid(base) || !patterns(read) || !patterns(write) || (taskBranch !== '' && !valid(taskBranch)) ||
                typeof workspace !== 'string' || (workspace !== '' && !aliasPattern.test(workspace))) {
                return outgoing.writeHead(503).end();
            }
            projects.push({ alias, base, read, write, workspace, taskBranch, push: entry.write && ready });
        }
        outgoing.writeHead(200, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' });
        outgoing.end(JSON.stringify({ version: 1, projects }));
    } catch {
        outgoing.writeHead(503).end();
    }
}

function refusePush(outgoing, reason) {
    outgoing.writeHead(403, { 'Content-Type': 'text/plain; charset=utf-8', 'Cache-Control': 'no-store' });
    outgoing.end('Atrice: ' + reason + '\n');
}

// Для проверяемой проекции backend работает только с собственной копией
// запроса. Подмена current/refs после сверки не меняет байты ответа.
async function checkReplica(bare, proof, env) {
    const git = async (...args) => (await execute('git', ['-C', bare, ...args],
        { env, encoding: 'buffer', timeout: 20000 })).stdout;
    const head = await git('symbolic-ref', '--no-recurse', 'HEAD');
    const refs = await git('for-each-ref', '--sort=refname', '--format=%(refname) %(objectname) %(objecttype) %(symref)');
    const actual = createHash('sha256').update(head).update(refs).digest('hex');
    if (actual !== proof.refsSha256 || (await git('rev-parse', '--is-shallow-repository')).toString() !== 'false\n' ||
        (await git('fsck', '--strict', '--full', '--no-reflogs', '--unreachable', '--no-progress')).length) {
        throw new Error('Проекция изменилась.');
    }
}

async function prepareReplica(root, published, view, proof, receiving) {
    const temporary = await fs.promises.mkdtemp(path.join(root, 'receive-'));
    const bare = path.join(temporary, 'clean.git');
    try {
        const env = { ...mirrorEnvironment(root), GIT_ALLOW_PROTOCOL: 'file', GIT_NO_REPLACE_OBJECTS: '1' };
        const options = proof ? ['--no-local', '-c', 'transfer.fsckObjects=true'] : ['--no-hardlinks'];
        await execute('git', ['clone', '-q', '--bare', ...options, '--no-tags', '--template=',
            path.join(published, view, 'clean.git'), bare], { env, timeout: 20000 });
        if (proof) await checkReplica(bare, proof, env);
        if (!receiving) return temporary;
        await execute('git', ['-C', bare, 'config', 'receive.maxInputSize', '256m'], { env, timeout: 5000 });
        await execute('git', ['-C', bare, 'config', 'receive.denyNonFastForwards', 'true'], { env, timeout: 5000 });
        const hooks = path.join(bare, 'hooks');
        await fs.promises.mkdir(hooks);
        await fs.promises.writeFile(path.join(hooks, 'pre-receive'),
            '#!/bin/sh\nexec python3 "$AT_PUBLISH_HOOK"\n', { mode: 0o700 });
        return temporary;
    } catch (error) {
        await fs.promises.rm(temporary, { recursive: true, force: true });
        throw error;
    }
}

function createGitHandler(repositoryConfig = process.env.GIT_MIRROR_CONFIG ?? configPath,
    root = process.env.GIT_MIRROR_ROOT ?? mirrorRoot, locator = locate,
    publishedRoot = process.env.GIT_HOST_PUBLISHED_ROOT, publishSocket = process.env.GIT_HOST_PUBLISH_SOCKET) {
    return async (incoming, outgoing) => {
        if (publishedRoot && incoming.method === 'GET' && incoming.url === '/atrice/capabilities') {
            return serveCapabilities(publishedRoot, publishSocket, outgoing);
        }
        const route = routeOf(incoming.method, incoming.url);
        if (!route) return outgoing.writeHead(404).end();

        const writing = route.operation === 'git-receive-pack';
        let target;
        if (publishedRoot) {
            try {
                target = publishedTarget(publishedRoot, route.alias);
            } catch {
                return outgoing.writeHead(503).end();
            }
            if (!target) return outgoing.writeHead(404).end();
            if (writing && !target.write) return refusePush(outgoing, 'Проект доступен только для чтения.');
            if (writing && !await publishAvailable(publishSocket)) {
                return refusePush(outgoing, 'Обработчик push недоступен. Проверьте фоновую службу в настройках Git.');
            }
        } else {
            // Прежний режим с токеном в контейнере шлюза обслуживает только
            // одно назначение: несколько проектов доступны лишь через хост.
            if (route.alias !== legacyAlias) return outgoing.writeHead(404).end();
            let config;
            try {
                config = readRepository(repositoryConfig);
            } catch (error) {
                return outgoing.writeHead(error.code === 'ENOENT' ? 404 : 503).end();
            }
            if (writing && (!config.write || !isWritableBranch(config.writeBranch))) {
                return outgoing.writeHead(403).end();
            }
        }
        if (route.requestType && incoming.headers['content-type'] !== route.requestType) {
            return outgoing.writeHead(415).end();
        }
        const encoding = incoming.headers['content-encoding'];
        if (route.operation === 'git-receive-pack' && encoding && encoding !== 'identity') {
            return outgoing.writeHead(415).end();
        }
        const storeRoot = target ? target.root : undefined;
        let servingRoot = storeRoot || root;
        let location = storeRoot
            ? publishedGeneration(storeRoot)
            : await locator(root, incoming.method === 'GET' ? 'sync' : 'resolve');
        if (outgoing.destroyed || incoming.socket?.destroyed) return;
        if (!location) return outgoing.writeHead(incoming.method === 'GET' ? 502 : 409).end();

        if (target?.dedicated) {
            if (!await publishAvailable(publishSocket, 'access ' + target.project + ' ' + location)) {
                return outgoing.writeHead(403).end();
            }
            try {
                const current = publishedTarget(publishedRoot, route.alias);
                if (!current?.dedicated || current.root !== storeRoot || (writing && !current.write) ||
                    publishedGeneration(storeRoot) !== location) return outgoing.writeHead(409).end();
            } catch {
                return outgoing.writeHead(503).end();
            }
        }
        const view = location;
        const receiving = storeRoot && writing && incoming.method === 'POST';
        let replica;
        if (storeRoot) {
            try {
                if ((target.proof && target.proof.generation !== view) ||
                    !projectionMatches(storeRoot, view, target.proof)) return outgoing.writeHead(409).end();
            } catch {
                return outgoing.writeHead(503).end();
            }
        }
        if (storeRoot && (receiving || target.proof)) {
            try {
                replica = await prepareReplica(root, storeRoot, location, target.proof, receiving);
                if (target.proof) {
                    const probe = projectionProbe(route.alias, target);
                    if (!await publishAvailable(publishSocket, probe)) throw new Error('Нет разрешения хоста.');
                    const current = publishedTarget(publishedRoot, route.alias);
                    if (current?.root !== storeRoot || projectionProbe(route.alias, current) !== probe ||
                        publishedGeneration(storeRoot) !== view) {
                        throw new Error('Снимок изменился.');
                    }
                }
            } catch {
                if (replica) await fs.promises.rm(replica, { recursive: true, force: true });
                return outgoing.writeHead(503).end();
            }
            if (outgoing.destroyed || incoming.socket?.destroyed) {
                await fs.promises.rm(replica, { recursive: true, force: true });
                return;
            }
            servingRoot = root;
            location = path.basename(replica);
        }
        const backendArgs = publishedRoot && writing
            ? ['-c', 'http.receivepack=true', 'http-backend']
            : ['http-backend'];
        const backend = spawn('git', backendArgs, {
            env: {
                ...mirrorEnvironment(servingRoot),
                GIT_PROJECT_ROOT: servingRoot,
                GIT_HTTP_EXPORT_ALL: '1',
                PATH_INFO: '/' + location + route.pathInfo,
                QUERY_STRING: route.query,
                REQUEST_METHOD: incoming.method,
                CONTENT_TYPE: incoming.headers['content-type'] ?? '',
                CONTENT_LENGTH: incoming.headers['content-length'] ?? '',
                HTTP_CONTENT_ENCODING: incoming.headers['content-encoding'] ?? '',
                GIT_PROTOCOL: incoming.headers['git-protocol'] ?? '',
                REMOTE_USER: 'agent',
                REMOTE_ADDR: '127.0.0.1',
                ...(receiving ? {
                    AT_PUBLISH_HOOK: path.join(__dirname, 'host-push-hook.py'),
                    AT_PUBLISH_SOCKET: publishSocket,
                    AT_PUBLISHED_VIEW: view,
                    AT_PUBLISH_PROJECT: target.project,
                    TMPDIR: replica,
                } : {}),
            },
            stdio: ['pipe', 'pipe', 'ignore'],
            detached: true,
        });
        let exited = false;
        const stop = () => {
            if (exited) return;
            try {
                process.kill(-backend.pid, 'SIGKILL');
            } catch {}
        };
        const deadline = setTimeout(stop, 600000);
        backend.on('exit', () => {
            exited = true;
            clearTimeout(deadline);
        });
        if (replica) {
            backend.once('close', () => fs.promises.rm(replica, { recursive: true, force: true }).catch(() => {}));
        }
        backend.on('error', () => {
            clearTimeout(deadline);
            if (!outgoing.headersSent) outgoing.writeHead(502).end();
            else outgoing.destroy();
        });
        outgoing.on('close', () => {
            if (!outgoing.writableFinished && route.operation !== 'git-receive-pack') stop();
        });
        let received = 0;
        incoming.on('data', chunk => {
            received += chunk.length;
            if (received > maxRequestBytes) {
                incoming.destroy();
                stop();
            }
        });
        incoming.on('error', stop);
        backend.stdin.on('error', stop);
        backend.stdout.on('error', stop);
        incoming.pipe(backend.stdin);
        respond(backend, outgoing, stop);
    };
}

const capabilities = ['--host-publication', '--host-write', '--host-projects', '--host-branches', '--host-chat',
    '--host-projection'];
if (require.main === module && !capabilities.includes(process.argv[2])) {
    try {
        const settings = process.argv[2] === '--settings';
        const branchMap = process.argv[2] === '--read-branches';
        const config = readRepository(process.argv[settings || branchMap ? 3 : 2]);
        const aliases = config.branches.map(([alias, branch]) => `${alias}=${branch}`).join(',');
        if (branchMap) console.log(aliases);
        if (settings) {
            const branch = config.write && isWritableBranch(config.writeBranch) ? config.writeBranch : '';
            const fields = [config.provider, config.origin, config.repository, config.write, branch];
            if (aliases) {
                fields[4] ||= '-';
                fields.push(aliases);
            }
            console.log(fields.join(' '));
        }
    } catch {
        console.error('Некорректный репозиторий, токен или режим записи Git-шлюза.');
        process.exitCode = 1;
    }
}

module.exports = { createGitHandler, gitHost };
