const { writeFileSync } = require('node:fs');
const { basename, resolve } = require('node:path');

// 不从测试输出猜计数；使用 Node 24 的全局汇总事件。
function normFile(p) {
    const abs = resolve(p);
    return process.platform === 'win32' ? abs.toLowerCase() : abs;
}

module.exports = async function* (events) {
    const verbose = process.env.AIONSHOME_TEST_VERBOSE === '1';
    const expectedRaw = process.env.AIONSHOME_EXPECTED_TARGETS || '';
    const expectedTargets = expectedRaw ? JSON.parse(expectedRaw) : [];
    const stderr = new Map();
    const seenFiles = new Set();
    for await (const { type, data } of events) {
        const file = data.file && resolve(data.file);
        if (!verbose && type === 'test:stderr' && file) {
            stderr.set(file, ((stderr.get(file) || '') + data.message).slice(-4096));
        } else if (!verbose && type === 'test:fail') {
            const error = data.details.error;
            if (data.todo || error.failureType === 'subtestsFailed') continue;
            const cause = error.cause ?? error;
            const where = file ? basename(file) + ':' + data.line : '';
            const message = (cause.stack ?? String(cause)).split(/\r?\n/).slice(0, 20).join('\n');
            yield 'FAIL: ' + data.name + ' (' + where + ')\n' + message + '\n';
            if (error.exitCode != null && stderr.has(file)) {
                const lines = stderr.get(file).trim().split(/\r?\n/);
                const diagnostic = lines.slice(-20).filter(line => /\b(?:\w*Error|Exception):/.test(line)).at(-1);
                yield (diagnostic || lines.at(-1)) + '\n';
            }
        } else if (type === 'test:summary') {
            if (file) {
                const { passed, failed, cancelled, skipped, todo } = data.counts;
                // Node 24 对空文件不发文件级 summary，却会伪造一条 name === file 的全局 pass。
                if ((passed + failed + cancelled + skipped + todo) > 0) {
                    seenFiles.add(normFile(file));
                }
                stderr.delete(file);
            } else {
                const emptyTargets = expectedTargets.filter(target => !seenFiles.has(normFile(target)));
                for (const target of emptyTargets) {
                    yield 'EMPTY: ' + basename(target) + ' 未收集到任何用例\n';
                }
                const { passed, failed, cancelled, skipped, todo } = data.counts;
                const payload = { passed, failed: failed + cancelled, skipped: skipped + todo };
                if (emptyTargets.length > 0) {
                    payload.empty_targets = emptyTargets;
                }
                writeFileSync(process.env.AIONSHOME_TEST_REPORT, JSON.stringify(payload));
            }
        }
    }
};
