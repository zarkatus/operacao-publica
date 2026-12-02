"""CÓPIA de zarkatus/portoes (portoes_kit/publicou.py); não editar aqui.
P6 · publicou mesmo: o que está NO AR é byte a byte o que foi montado deste commit.

Cicatriz 02/12: deploy com pytest de 9 min estourou o timeout e não publicou; todos acharam que estava no ar.
Confere TODOS os arquivos do diretório publicado (até `teto`, em paralelo; amostra fixa não pega deploy que só mudou
outro arquivo), sem cache (?portoes=<sha>), com novas tentativas (a borda leva segundos).
- Arquivos de configuração da Cloudflare (_headers, _redirects, _routes.json, _worker.js) não são servidos: ficam fora.
- HTML: a borda injeta o link `/cdn-cgi/content`, o script `__CF$cv$params` e o beacon do Web Analytics; só esses três trechos são removidos antes
  de comparar (controle: qualquer outra diferença reprova).
Modo 'marcador': um arquivo do site com o commit (ex.: /versao.txt) tem de conter o sha mesclado.
"""
import concurrent.futures as cf, hashlib, re, time, urllib.request
from pathlib import Path

CONFIG = {'_headers', '_redirects', '_routes.json', '_worker.js'}
INJ = [re.compile(rb'<a href="[^"]*/cdn-cgi/content\?[^"]*"[^>]*>.*?</a>', re.S),
       re.compile(rb'<script>\(function\(\)\{function c\(\)\{var b=a\.contentDocument.*?</script>', re.S),
       re.compile(rb'<script[^>]*src="https://static\.cloudflareinsights\.com/beacon[^"]*"[^>]*></script>\n?', re.S)]


def _baixar(url, timeout=30):
    req = urllib.request.Request(url, headers={'Cache-Control': 'no-cache', 'User-Agent': 'portoes-kit/1'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


# Ofuscação de e-mail da borda (Email Address Obfuscation): o e-mail vira data-cfemail (hex, XOR com o 1º byte)
# e entra um script email-decode. Desfazemos para comparar com o montado (cicatriz 02/12: termos/privacidade do PWA PH).
CFMAIL_TX = re.compile(rb'<(a|span)\b[^>]*class="__cf_email__"[^>]*data-cfemail="([0-9a-fA-F]+)"[^>]*>\[email&#160;protected\]</\1>')
CFMAIL_HREF = re.compile(rb'href="/cdn-cgi/l/email-protection#([0-9a-fA-F]+)"')
CFMAIL_JS = re.compile(rb'<script data-cfasync="false" src="/cdn-cgi/scripts/[^"]+/cloudflare-static/email-decode\.min\.js"></script>')


def _cfmail(h):
    x = bytes.fromhex(h.decode()); return bytes(c ^ x[0] for c in x[1:])


def _norm(rel, b):
    if rel.lower().endswith(('.html', '.htm')):
        for rx in INJ:
            b = rx.sub(b'', b)
        b = CFMAIL_JS.sub(b'', b)
        b = CFMAIL_TX.sub(lambda m: _cfmail(m.group(2)), b)
        b = CFMAIL_HREF.sub(lambda m: b'href="mailto:' + _cfmail(m.group(1)) + b'"', b)
    return hashlib.sha256(b).hexdigest()


def amostra(saida, teto=400):
    saida = Path(saida)
    fs = sorted(p for p in saida.rglob('*') if p.is_file() and p.name not in CONFIG)
    return fs[:teto]


def _url(base, rel, sha):
    if rel == 'index.html':
        rel = ''
    elif rel.endswith('/index.html'):
        rel = rel[:-len('index.html')]
    return f'{base}/{rel}?portoes={sha[:12] or "x"}'


def conferir(saida, base, sha='', teto=400, tentativas=6, espera=10, marcador=None, n=None):
    base = base.rstrip('/'); saida = Path(saida); achados = []
    if marcador:
        for t in range(tentativas):
            try:
                corpo = _baixar(f'{base}/{marcador.lstrip("/")}?portoes={sha[:12]}').decode('utf-8', 'replace')
                if sha and sha[:12] in corpo:
                    return dict(ok=True, medido=f'marcador contém {sha[:12]}', achados=[])
                achados = [f'marcador {marcador} sem o commit {sha[:12]}: {corpo[:80]!r}']
            except Exception as e:
                achados = [f'marcador {marcador}: {e}']
            time.sleep(espera)
        return dict(ok=False, medido='marcador divergente', achados=achados)
    arqs = amostra(saida, teto)
    if not arqs:
        return dict(ok=False, medido='nada a conferir', achados=['diretório publicado vazio'])
    pend = {p.relative_to(saida).as_posix(): _norm(p.name, p.read_bytes()) for p in arqs}
    total = len(pend)

    def um(item):
        rel, h = item
        try:
            vivo = _norm(rel, _baixar(_url(base, rel, sha)))
            return rel, None if vivo == h else f'{rel}: no ar {vivo[:12]} != montado {h[:12]}'
        except Exception as e:
            return rel, f'{rel}: {e}'
    for t in range(tentativas):
        with cf.ThreadPoolExecutor(8) as ex:
            res = list(ex.map(um, list(pend.items())))
        achados = [e for _, e in res if e]
        for rel, e in res:
            if not e:
                pend.pop(rel)
        if not pend:
            return dict(ok=True, medido=f'{total} arquivos iguais no ar', achados=[])
        if t < tentativas - 1:
            time.sleep(espera)
    return dict(ok=False, medido=f'{len(pend)} de {total} divergem', achados=achados)
