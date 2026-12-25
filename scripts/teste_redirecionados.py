#!/usr/bin/env python3
"""Teste do redirecionamento por lista (redirecionados.json) em multi.py. Rodar: python scripts/teste_redirecionados.py
Controles negativos: destino fora de *.pages.dev, http, com caminho/curinga e label invalido NAO viram redirecionamento;
pasta de site com `_redirects` proprio continua REPROVADA pelo checador (a lista nao abre essa porta)."""
import json, pathlib, sys, tempfile
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import multi, checar_pasta_site as regra

def main():
    falhas = []
    def ok(cond, msg):
        if not cond: falhas.append(msg)
    with tempfile.TemporaryDirectory() as t:
        t = pathlib.Path(t)
        # 1) leitura da lista
        (t / "redirecionados.json").write_text(json.dumps({
            "ad": "https://sistema-gente-ad.pages.dev/",          # valido (barra final sai)
            "x1": "http://sistema-gente-ad.pages.dev",             # http: recusa
            "x2": "https://evil.example.com",                      # fora de pages.dev: recusa
            "x3": "https://a.pages.dev/caminho",                   # com caminho: recusa
            "x4": "https://*.pages.dev",                           # curinga: recusa
            "X_Ruim": "https://ok.pages.dev",                      # label invalido: recusa
        }), encoding="utf-8")
        r = multi.ler_redirecionados(t)
        ok(r == {"ad": "https://sistema-gente-ad.pages.dev"}, f"lista lida errada: {r}")
        (t / "redirecionados.json").write_text("{quebrado", encoding="utf-8")
        ok(multi.ler_redirecionados(t) == {}, "json quebrado deveria dar vazio")
        # 2) montagem
        out = t / "out"
        multi.montar(t, out, "ad", "abc123", False, "https://sistema-gente-ad.pages.dev")
        ok((out / "_redirects").read_text() == "/* https://sistema-gente-ad.pages.dev/:splat 301\n", "_redirects errado")
        ok("noindex" in (out / "_headers").read_text(), "falta noindex no redirecionado")
        ok(not (out / "index.html").exists(), "redirecionado nao deve servir pagina propria")
        # 3) site normal NAO ganha _redirects
        pasta = t / "site"; pasta.mkdir(); (pasta / "index.html").write_text("<html><title>x</title></html>", encoding="utf-8")
        out2 = t / "out2"; multi.montar(pasta, out2, "site", "abc123", False)
        ok(not (out2 / "_redirects").exists(), "site normal ganhou _redirects")
        # 4) controle negativo do checador: pasta com _redirects continua reprovada
        pasta2 = t / "site2"; pasta2.mkdir(); (pasta2 / "index.html").write_text("<html><title>x</title></html>", encoding="utf-8")
        (pasta2 / "_redirects").write_text("/* https://evil.example.com/:splat 301\n", encoding="utf-8")
        erros, _ = regra.checar(pasta2, "site2")
        ok(any("_redirects" in e for e in erros), f"checador deixou passar _redirects: {erros[:2]}")
    if falhas:
        print("FALHOU:\n- " + "\n- ".join(falhas)); sys.exit(1)
    print("teste_redirecionados: tudo certo (6 verificacoes, 3 controles negativos)")

if __name__ == "__main__":
    main()
