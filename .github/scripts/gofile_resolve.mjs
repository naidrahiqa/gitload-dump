// Resolve a Gofile share link (https://gofile.io/d/<code>) into a direct
// download URL, filename and guest-account cookie.
//
// Usage: node gofile_resolve.mjs <gofile-url-or-code> <output-json>

import fs from 'node:fs';
import vm from 'node:vm';

const UA = 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36';
const LANG = 'en-US';

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function loadWebsiteTokenGenerator() {
  const urls = [
    'https://gofile.io/js/wt.obf.js',
    'https://gofile.io/dist/js/wt.obf.js',
  ];
  for (const url of urls) {
    try {
      const res = await fetch(url, { headers: { 'User-Agent': UA } });
      if (!res.ok) continue;
      const code = await res.text();
      if (!code.includes('generateWT')) continue;
      const sandbox = {
        navigator: {
          userAgent: UA,
          language: LANG,
          languages: [LANG],
          platform: 'Linux x86_64',
          hardwareConcurrency: 8,
        },
        location: { href: 'https://gofile.io/' },
        document: { referrer: 'https://gofile.io/', cookie: '' },
      };
      vm.createContext(sandbox);
      vm.runInContext(code, sandbox);
      if (typeof sandbox.generateWT === 'function') {
        return (accountToken) => sandbox.generateWT(accountToken);
      }
    } catch {
      // try next URL
    }
  }
  throw new Error('Gagal memuat generator website-token Gofile');
}

async function createGuestAccount() {
  for (let attempt = 1; attempt <= 3; attempt++) {
    const res = await fetch('https://api.gofile.io/accounts', {
      method: 'POST',
      headers: { 'User-Agent': UA },
    });
    const body = await res.json().catch(() => ({}));
    if (body.status === 'ok' && body.data && body.data.token) {
      return body.data.token;
    }
    if (attempt === 3) {
      throw new Error(`Gagal membuat akun guest Gofile: ${body.status || res.status}`);
    }
    await sleep(2000 * attempt);
  }
  throw new Error('Gagal membuat akun guest Gofile');
}

function collectFiles(node, out = []) {
  if (!node) return out;
  if (node.type === 'file') {
    out.push(node);
    return out;
  }
  if (node.children) {
    for (const child of Object.values(node.children)) {
      collectFiles(child, out);
    }
  }
  return out;
}

async function main() {
  const input = process.argv[2];
  const outFile = process.argv[3];
  if (!input || !outFile) {
    throw new Error('Usage: gofile_resolve.mjs <gofile-url-or-code> <output-json>');
  }
  const match = input.match(/gofile\.io\/d\/([A-Za-z0-9]+)/);
  const code = match ? match[1] : input.trim().replace(/^\/+|\/+$/g, '');
  if (!/^[A-Za-z0-9]+$/.test(code)) {
    throw new Error(`Share code Gofile tidak valid: ${input}`);
  }

  const token = await createGuestAccount();
  const generateWT = await loadWebsiteTokenGenerator();

  let payload = null;
  for (let attempt = 1; attempt <= 3; attempt++) {
    const wt = generateWT(token);
    const url = `https://api.gofile.io/contents/${encodeURIComponent(code)}?page=1&pageSize=1000&sortField=name&sortDirection=1`;
    const res = await fetch(url, {
      headers: {
        Authorization: `Bearer ${token}`,
        'X-Website-Token': wt,
        'X-BL': LANG,
        'User-Agent': UA,
        Referer: 'https://gofile.io/',
      },
    });
    const body = await res.json().catch(() => ({}));
    if (body.status === 'ok') {
      payload = body.data;
      break;
    }
    if (body.status === 'error-rateLimit') {
      await sleep(3000 * attempt);
      continue;
    }
    if (body.status === 'error-notPremium' && attempt < 3) {
      await sleep(500 * attempt);
      continue;
    }
    throw new Error(`Gofile API error: ${body.status || res.status}`);
  }
  if (!payload) {
    throw new Error('Gofile API tidak merespons');
  }
  if (payload.canAccess === false) {
    throw new Error('Konten Gofile tidak dapat diakses (mungkin butuh password)');
  }

  const files = collectFiles(payload);
  if (files.length === 0) {
    throw new Error('Tidak ada file di link Gofile tersebut');
  }
  if (files.length > 1) {
    const names = files.map((f) => f.name).join(', ');
    throw new Error(`Link Gofile berisi lebih dari satu file (${names}); gunakan link langsung ke satu file`);
  }
  const file = files[0];
  if (!file.link) {
    throw new Error('Gofile tidak memberikan link download');
  }

  const result = {
    url: file.link,
    filename: file.name,
    cookie: `accountToken=${token}`,
  };
  fs.writeFileSync(outFile, JSON.stringify(result), { mode: 0o600 });
  console.log(`Gofile resolved: ${file.name} (${file.size} bytes)`);
}

main().catch((err) => {
  console.error(`Error: ${err.message}`);
  process.exit(1);
});
