#!/usr/bin/env python3
"""Publicador agnóstico dos sites do grupo (repositório PÚBLICO: Actions grátis e ilimitado).

Por que existe (CVO 03/10/2026): "Tudo que tem essa frequência absurda, entenda primeiro se é necessário
e se for, coloque em repositório público com minutos ilimitados". O deploy por push de cada site privado
consumia ~550 min/7d da franquia de 2.000 min/mês; esgotada a franquia, TODO workflow privado para.

Como funciona (site novo = 1 entrada em sites.json + 1 deploy key; zero código, PGA-01):
  1. para cada site, lê o HEAD do ramo no repo privado (deploy key SÓ LEITURA daquele repo);
  2. compara com o commit da última publicação de produção no próprio Cloudflare Pages (a verdade mora lá);
  3. se mudou (ou FORCAR=true), clona raso, roda as etapas de curadoria DO PRÓPRIO REPO e publica com wrangler.
Opcionais por site: "historico": true clona com histórico e tags (sem blobs antigos; ex.: git describe na curadoria);
"caminhos": [pathspecs do git] = só republica se algum commit desde a última publicação tocar neles (commit que só
mexe em fonte interna fica "sem mudança de app" e não troca a versão de quem está usando).

Log público MUDO por desenho (PAR-01a): saída de curadoria e wrangler vai a arquivo; o log mostra só
contagens e "etapa N falhou". O detalhe da falha vai à central técnica (ntfy, AOP-01), nunca ao log.
Só biblioteca padrão.
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

RAIZ = pathlib.Path(__file__).resolve().parent.parent
SITES = json.loads((RAIZ / "sites.json").read_text(encoding="utf-8"))["sites"]
_NOMES = ("CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID", "NTFY_TOPICO", "HC_PING_PUBLICAR_SITES",
          "PLAT_SUPABASE_MANAGEMENT_PAT", "CLOUDFLARE_DNS_TOKEN_INNOVAPEOPLE")
SEG = {n: os.environ.pop(n, "") for n in _NOMES}  # sai do ambiente: etapas do repo privado nunca herdam
try:
    CHAVES = json.loads(os.environ.pop("DEPLOY_KEYS", "") or "{}")  # {"<repo>": "<chave privada só leitura>"}
except ValueError:
    CHAVES = {}
CF_TOKEN = SEG.get("CLOUDFLARE_API_TOKEN", "")
CF_CONTA = SEG.get("CLOUDFLARE_ACCOUNT_ID", "")
ALVO = (os.environ.get("SITE") or "").strip()
FORCAR = (os.environ.get("FORCAR") or "").strip() == "true"


RELATORIOS = {}  # chave do site -> unidades com estado != atual (publicar() preenche; main() avisa)


class Falha(Exception):
    def __init__(self, curto, detalhe=""):
        super().__init__(curto)
        self.curto, self.detalhe = curto, detalhe


def env_ssh(repo, tmp):
    k = CHAVES.get(repo)
    if not k:
        raise Falha("deploy key ausente em DEPLOY_KEYS")
    p = pathlib.Path(tmp) / "k"
    p.write_text(k.strip() + "\n", encoding="utf-8")
    p.chmod(0o600)
    e = dict(os.environ)
    e["GIT_SSH_COMMAND"] = (f"ssh -i {p} -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new "
                            f"-o UserKnownHostsFile={tmp}/kh")
    return e


def sha_remoto(site, env):
    url = f"git@github.com:zarkatus/{site['repo']}.git"
    r = subprocess.run(["git", "ls-remote", url, f"refs/heads/{site.get('ramo', 'main')}"],
                       env=env, capture_output=True, text=True, timeout=90)
    if r.returncode or not r.stdout.strip():
        raise Falha(f"ls-remote rc={r.returncode}", r.stderr[-800:])
    return r.stdout.split()[0]


def sha_publicado(site):
    url = (f"https://api.cloudflare.com/client/v4/accounts/{CF_CONTA}/pages/projects/"
           f"{site['projeto']}/deployments?env=production")
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {CF_TOKEN}"})
    # 02/11/2026: 429/5xx passageiro da API derrubava a publicação inteira (36 runs vermelhas em 7 dias)
    for tent in range(4):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                res = json.load(resp).get("result") or []
            break
        except urllib.error.HTTPError as e:
            if e.code != 429 and e.code < 500 or tent == 3:
                raise
            time.sleep(5 * 3 ** tent)
        except (urllib.error.URLError, TimeoutError):
            if tent == 3:
                raise
            time.sleep(5 * 3 ** tent)
    for d in res:  # mais recente primeiro; ignora publicação que não terminou bem
        if (d.get("latest_stage") or {}).get("status") == "success":
            return ((d.get("deployment_trigger") or {}).get("metadata") or {}).get("commit_hash")
    return None


def rodar(cmd, cwd, env, log, timeout=900, shell=False):
    with open(log, "a", encoding="utf-8") as f:
        f.write(f"\n$ {cmd}\n")
        f.flush()
        return subprocess.run(cmd, cwd=cwd, env=env, shell=shell, stdout=f, stderr=subprocess.STDOUT,
                              timeout=timeout).returncode


def cauda(log, n=40):
    try:
        return "\n".join(pathlib.Path(log).read_text(encoding="utf-8", errors="replace").splitlines()[-n:])
    except OSError:
        return ""


def sem_mudanca_de_app(site, d, pub, got):
    """True só quando há última publicação conhecida no clone e nenhum commit desde ela toca os `caminhos`."""
    if FORCAR or not pub or not site.get("caminhos"):
        return False
    if subprocess.run(["git", "cat-file", "-e", f"{pub}^{{commit}}"], cwd=d, capture_output=True).returncode:
        return False  # publicação anterior fora do histórico (deploy manual, force-push): publica
    r = subprocess.run(["git", "diff", "--name-only", pub, got, "--", *site["caminhos"]], cwd=d,
                       capture_output=True, text=True)
    return r.returncode == 0 and not r.stdout.strip()


def chave(site):
    """Identidade da entrada (estado, filtro SITE): "id" quando o mesmo repo publica mais de um projeto."""
    return site.get("id") or site["repo"]


def pacto95(d, env, log):
    """CPP-01 (CVO 07/11/2026): nenhum consumo sem provisionamento. Antes de montar ou publicar QUALQUER alvo, o clone
    tem de ter pacto95.json + pacto95.selo conferindo e todo consumidor derivado do código (Edge Function, cron do
    Actions) no manifesto. Verificador: scripts/pacto95-selo.mjs (cópia da canônica em painel-controle). Falha fechada."""
    if rodar(["node", str(RAIZ / "scripts" / "pacto95-selo.mjs"), str(d)], d, env, log, timeout=120):
        raise Falha("pacto95 (CPP-01) recusou: consumo sem escrituração", cauda(log))


def publicar_funcoes(site, env, tmp, pub=None):
    """tipo "supabase-funcoes": publica só as Edge Functions tocadas desde o último commit publicado (estado no
    cache, estado/falhas.json → _funcoes; sem cache vale site["base_sha"]), pelo script do próprio repo
    (site["script"]). Sem nenhum dos dois = todas."""
    d = pathlib.Path(tmp) / "r"
    log = pathlib.Path(tmp) / "saida.log"
    url = f"git@github.com:zarkatus/{site['repo']}.git"
    if rodar(["git", "clone", "-q", "--filter=blob:none", "--branch", site.get("ramo", "main"), url, str(d)],
             tmp, env, log, timeout=600):
        raise Falha("clone falhou", cauda(log))
    got = subprocess.run(["git", "rev-parse", "HEAD"], cwd=d, capture_output=True, text=True).stdout.strip()
    pacto95(d, env, log)
    pat = SEG.get(site.get("segredo_pat", "PLAT_SUPABASE_MANAGEMENT_PAT"))
    if not pat:
        raise Falha("PAT do Supabase ausente no ambiente do publicador")
    e = dict(env, SUPABASE_MANAGEMENT_PAT=pat, PROJECT_ID=site["projeto_supabase"])
    e.pop("CHANGED_FILES", None)
    if pub and not FORCAR and not subprocess.run(["git", "cat-file", "-e", f"{pub}^{{commit}}"], cwd=d,
                                                  capture_output=True).returncode:
        r = subprocess.run(["git", "diff", "--name-only", pub, got, "--", *site["caminhos"]], cwd=d,
                           capture_output=True, text=True)
        if r.returncode == 0 and not r.stdout.strip():
            return got, None
        e["CHANGED_FILES"] = r.stdout
    rc = rodar(site["script"], d, e, log, timeout=1800, shell=True)
    if rc:
        raise Falha(f"deploy de funções rc={rc}", cauda(log))
    n = len([x for x in (e.get("CHANGED_FILES") or "").splitlines() if x.strip()]) or "todas as"
    return got, n


def publicar(site, sha, env, tmp, pub=None):
    d = pathlib.Path(tmp) / "r"
    log = pathlib.Path(tmp) / "saida.log"
    url = f"git@github.com:zarkatus/{site['repo']}.git"
    raso = ["--filter=blob:none"] if site.get("historico") else ["--depth", "1"]
    if rodar(["git", "clone", "-q", *raso, "--branch", site.get("ramo", "main"), url, str(d)],
             tmp, env, log, timeout=600):
        raise Falha("clone falhou", cauda(log))
    got = subprocess.run(["git", "rev-parse", "HEAD"], cwd=d, capture_output=True, text=True).stdout.strip()
    pacto95(d, env, log)
    if sem_mudanca_de_app(site, d, pub, got):
        return got, None
    env_etapa = dict(env, GITHUB_WORKSPACE=str(d))  # script que lê a variável em vez do argumento acha o clone
    for i, etapa in enumerate(site.get("etapas") or [], 1):
        if rodar(etapa.replace("{dir}", str(d)), d, env_etapa, log, shell=True):
            raise Falha(f"etapa {i} de curadoria reprovou", cauda(log))
    saida = d / site["saida"]
    n = sum(1 for p in saida.rglob("*") if p.is_file()) if saida.is_dir() else 0
    if not n:
        raise Falha("diretório curado vazio", cauda(log))
    e = dict(env, CLOUDFLARE_API_TOKEN=CF_TOKEN, CLOUDFLARE_ACCOUNT_ID=CF_CONTA)
    rc = rodar(["npx", "--yes", "wrangler@3", "pages", "deploy", site["saida"],
                f"--project-name={site['projeto']}", f"--branch={site.get('ramo_cf', 'main')}",
                f"--commit-hash={got}", "--commit-message=operacao-publica", "--commit-dirty=true"],
               d, e, log, timeout=900)
    if rc:
        raise Falha(f"wrangler rc={rc}", cauda(log))
    conferir_no_ar(site, saida, got)
    RELATORIOS[chave(site)] = unidades_nao_atuais(d, site)   # lido do artefato, só com wrangler ok
    return got, n


def conferir_no_ar(site, saida, got):
    """P6 'publicou mesmo' (fio portoes-produtos-digitais, cicatriz 02/12: deploy estourou o tempo e não publicou, e todos
    acharam que estava no ar). Só para site com `url_no_ar` no sites.json: o que a URL serve tem de ser byte a byte o que
    foi montado deste commit. Falha = Falha (não grava como publicado; o próximo ciclo tenta de novo e a central é avisada)."""
    base = site.get("url_no_ar")
    if not base:
        return
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
    import portoes_publicou
    r = portoes_publicou.conferir(saida, base, sha=got, tentativas=6, espera=10)
    if not r["ok"]:
        raise Falha(f"P6 publicou-mesmo: {r['medido']}", " | ".join(r["achados"][:8]))
    print(f"  P6 publicou-mesmo: {r['medido']} ({base})")


def publicar_multi_ciclo(s, k, estado):
    """tipo "multi" (um repo, uma pasta por subdominio; ver scripts/multi.py). Devolve (falhas_novas, pendentes).
    Cache em estado/falhas.json -> _multi: [HEAD, epoch, tudo_ok]. Pula se o HEAD nao mudou (tudo ok: ate 6 h, que
    tambem e o autoconserto de dominio/DNS; com falha: 30 min). Um repo com erro nao derruba os demais sites."""
    import multi
    cab = estado.setdefault("_multi", {})
    with tempfile.TemporaryDirectory() as tmp:
        rem = None
        try:
            env = env_ssh(s["repo"], tmp)
            rem = sha_remoto(s, env)
            ag = cab.get(k)
            if ag and len(ag) > 3 and ag[3] == multi.VERSAO and ag[0] == rem and not FORCAR and time.time() - ag[1] < (6 * 3600 if ag[2] else 1800):
                print(f"{k}: em dia ({rem[:7]}, conferido ha {int(time.time() - ag[1]) // 60} min)")
                return [], ([] if ag[2] else [k])
            dns_tok = SEG.get(s.get("segredo_dns", ""), "")
            if not dns_tok:
                raise Falha("token DNS do multi ausente no ambiente do publicador")
            ctx = {"cf_token": CF_TOKEN, "conta": CF_CONTA, "dns_token": dns_tok, "forcar": FORCAR,
                   "estado": estado, "rodar": rodar, "cauda": cauda, "pacto95": pacto95, "env_base": env}
            head, linhas, novas, pend = multi.rodar(s, env, tmp, ctx)
            for ln in linhas:
                print(ln)
            cab[k] = [head, time.time(), not (novas or pend), multi.VERSAO]
            return novas, pend
        except Exception as ex:
            curto = getattr(ex, "curto", type(ex).__name__)  # Falha daqui ou de multi.py
            detalhe = getattr(ex, "detalhe", str(ex))
            if estado.get(k) == [rem, curto]:
                print(f"{k}: FALHOU de novo, {curto} (central ja avisada)")
                return [], [k]
            estado[k] = [rem, curto]
            print(f"{k}: FALHOU, {curto} (detalhe na central tecnica)")
            return [f"{k}: {curto}\n{detalhe}"], []


def avisar_central(texto, titulo="publicar-sites falhou", tag="warning"):
    """Envia à central técnica (ntfy). Devolve o RECIBO (id da mensagem que o ntfy devolve) ou None. I4 (09/12/2026):
    o recibo é conferido lendo o tópico de volta (confirmar_recibo) e vai ao log só como id, nunca o tópico."""
    topico = SEG.get("NTFY_TOPICO")
    if not topico:
        return None
    req = urllib.request.Request(f"https://ntfy.sh/{topico}", data=texto[:3800].encode("utf-8"),
                                 headers={"Title": f"operacao-publica: {titulo}", "Priority": "4",
                                          "Tags": tag})
    try:
        rid = json.loads(urllib.request.urlopen(req, timeout=20).read().decode("utf-8")).get("id")
    except Exception as ex:  # aviso nunca derruba o ciclo
        print(f"aviso à central falhou: {type(ex).__name__}")
        return None
    print(f"aviso à central enviado, recibo ntfy id={rid}")
    return rid


def confirmar_recibo(rid, janela="15m"):
    """Lê o tópico de volta (poll) e diz se a mensagem de id `rid` está lá: entrega observada, não suposta."""
    topico = SEG.get("NTFY_TOPICO")
    if not topico or not rid:
        return False
    try:
        corpo = urllib.request.urlopen(f"https://ntfy.sh/{topico}/json?poll=1&since={janela}", timeout=20).read().decode("utf-8")
        return any(json.loads(l).get("id") == rid for l in corpo.splitlines() if l.strip().startswith("{"))
    except Exception as ex:
        print(f"leitura do recibo falhou: {type(ex).__name__}")
        return False


def unidades_nao_atuais(d, site):
    """I19 (I4 F6/F3): opção agnóstica site["relatorio_unidades"] = arquivo JSON do artefato publicado (ex.:
    "abas-independencia.json") com unidades[] {unidade, estado, portao, motivo, sha, blob_reprovado}. Devolve a lista
    das com estado != "atual"; None se o site não pede o relatório ou o arquivo não pôde ser lido (aí nada muda)."""
    nome = site.get("relatorio_unidades")
    if not nome:
        return None
    try:
        dados = json.loads((pathlib.Path(d) / site["saida"] / nome).read_text(encoding="utf-8"))
        return [u for u in dados.get("unidades") or [] if isinstance(u, dict) and u.get("estado", "atual") != "atual"]
    except (OSError, ValueError, AttributeError):
        print(f"{chave(site)}: relatório de unidades ({nome}) ilegível; sem aviso desta vez")
        return None


def avisar_retidas(k, estado, lista, got, enviar=None):
    """Dedupe em estado["_retidas"][k] = conjunto (unidade, estado, blob_reprovado). Conjunto mudou = UMA mensagem
    com todas as unidades; igual = nada; voltou a zero = 1 mensagem de volta. lista None = site sem a opção."""
    if lista is None:
        return False
    enviar = enviar or avisar_central
    agora = sorted([str(u.get("unidade")), str(u.get("estado")), str(u.get("blob_reprovado") or "")] for u in lista)
    antes = estado.setdefault("_retidas", {}).get(k) or []
    if agora == antes:
        return False
    if not agora:
        enviar(f"{k}: todas as unidades voltaram ao HEAD ({got[:7]}). Nada mais retido ou fixado.",
               titulo="unidades de volta ao HEAD", tag="white_check_mark")
    else:
        linhas = []
        for u in lista:
            linhas.append(f"- {u.get('unidade')} [{u.get('estado')}]"
                          + (f" portão {u.get('portao')}" if u.get("portao") else "")
                          + (f": {u.get('motivo')}" if u.get("motivo") else "")
                          + f" · no ar a versão {str(u.get('sha') or '?')[:7]}"
                          + (f", reprovada {str(u.get('blob_reprovado'))[:7]}" if u.get("blob_reprovado") else ""))
            # E5 (26/11/2026): o arquivo infrator (relatório do ultimo_bom: arquivos_reprovados[{arquivo, blob}]), não só a unidade
            for a in (u.get("arquivos_reprovados") or [])[:6]:
                if isinstance(a, dict) and a.get("arquivo"):
                    linhas.append(f"    arquivo: {a['arquivo']}" + (f" (blob {str(a['blob'])[:7]})" if a.get("blob") else ""))
        enviar(f"{k}: {len(lista)} unidade(s) ficaram para trás na publicação de {got[:7]}; o resto foi ao ar.\n"
               + "\n".join(linhas)
               + "\nAção: corrigir e empurrar; ou fixar em scripts/abas/fixar.json (apagar a linha devolve ao HEAD).",
               titulo="unidades retidas ou fixadas", tag="warning")
    estado["_retidas"][k] = agora
    return True


def ping_vivo(falhou):
    url = SEG.get("HC_PING_PUBLICAR_SITES")
    if url:
        try:
            urllib.request.urlopen(url + ("/fail" if falhou else ""), timeout=15).read()
        except Exception:
            pass


def main():
    if not (CF_TOKEN and CF_CONTA):
        print("ERRO: segredos do Cloudflare ausentes")
        return 2
    alvo = [s for s in SITES if not ALVO or ALVO in (s["repo"], chave(s))]
    if ALVO and not alvo:
        print(f"ERRO: site '{ALVO}' não está em sites.json")
        return 2
    # Estado de falha (cache do Actions, estado/falhas.json): commit que reprovou não é retentado nem reavisado
    # a cada 5 min; volta a tentar com commit novo ou FORCAR=true. Perder o cache = no máximo um aviso repetido.
    arq_estado = RAIZ / "estado" / "falhas.json"
    try:
        estado = json.loads(arq_estado.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        estado = {}
    falhas, pendentes = [], []
    for s in alvo:
        rem = None
        k = chave(s)
        if s.get("tipo") == "multi":
            falhas_m, pend_m = publicar_multi_ciclo(s, k, estado)
            falhas.extend(falhas_m)
            pendentes.extend(pend_m)
            continue
        funcoes = s.get("tipo") == "supabase-funcoes"
        with tempfile.TemporaryDirectory() as tmp:
            try:
                env = env_ssh(s["repo"], tmp)
                rem = sha_remoto(s, env)
                pub = (estado.setdefault("_funcoes", {}).get(k) or s.get("base_sha")) if funcoes else sha_publicado(s)
                if rem == pub and not FORCAR:
                    print(f"{k}: em dia ({rem[:7]})")
                    estado.pop(k, None)
                    continue
                conferidos = estado.setdefault("_sem_app", {})
                if conferidos.get(k) == rem and not FORCAR:
                    print(f"{k}: em dia ({rem[:7]} sem mudança de app desde {str(pub)[:7]})")
                    continue
                if rem and (estado.get(k) or [None])[0] == rem and not FORCAR:
                    print(f"{k}: {rem[:7]} reprovou antes; aguarda commit novo (central já avisada)")
                    pendentes.append(k)
                    continue
                got, n = (publicar_funcoes if funcoes else publicar)(*((s, env, tmp, pub) if funcoes
                                                                       else (s, rem, env, tmp, pub)))
                if funcoes:
                    estado["_funcoes"][k] = got
                estado.pop(k, None)
                if n is None:
                    conferidos[k] = got
                    print(f"{k}: em dia ({got[:7]} sem mudança de app desde {str(pub)[:7]})")
                    continue
                conferidos.pop(k, None)
                if not funcoes:
                    avisar_retidas(k, estado, RELATORIOS.get(k), got)
                print(f"{k}: publicado {got[:7]} ({n} arquivos; antes {str(pub)[:7]})")
            except Exception as ex:
                curto = ex.curto if isinstance(ex, Falha) else type(ex).__name__
                detalhe = ex.detalhe if isinstance(ex, Falha) else str(ex)
                if estado.get(k) == [rem, curto]:
                    print(f"{k}: FALHOU de novo, {curto} (central já avisada)")
                    pendentes.append(k)
                else:
                    print(f"{k}: FALHOU, {curto} (detalhe na central técnica)")
                    falhas.append(f"{k}: {curto}\n{detalhe}")
                estado[k] = [rem, curto]
    arq_estado.parent.mkdir(exist_ok=True)
    arq_estado.write_text(json.dumps(estado), encoding="utf-8")
    if falhas:
        run = f"{os.environ.get('GITHUB_SERVER_URL', '')}/{os.environ.get('GITHUB_REPOSITORY', '')}/actions/runs/{os.environ.get('GITHUB_RUN_ID', '')}"
        avisar_central("Publicação de site falhou; o site segue na versão anterior.\n"
                       f"Ação: corrigir a curadoria/credencial e redisparar (gh workflow run publicar-sites.yml "
                       f"-R zarkatus/operacao-publica -f site=<repo>).\nRun: {run}\n\n" + "\n\n".join(falhas))
    ping_vivo(bool(falhas or pendentes))
    return 1 if (falhas or pendentes) else 0


if __name__ == "__main__":
    sys.exit(main())
