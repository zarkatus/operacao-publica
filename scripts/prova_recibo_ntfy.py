import sys,glob,os,pathlib
sys.path.insert(0,"scripts")
import publicar as p
fs=glob.glob("C:/Users/raphe/**/ntfy-central-tecnica.txt",recursive=True)
if not fs: print("cofre nao achado"); sys.exit(2)
t=pathlib.Path(fs[0]).read_text().strip().splitlines()[0].strip()
p.SEG["NTFY_TOPICO"]=t
rid=p.avisar_central("TESTE I4 (recibo do aviso, plataforma-renovacao-completa): ignore.",titulo="teste recibo I4",tag="white_check_mark")
print("rid",bool(rid), "confirmado:",p.confirmar_recibo(rid))
p.SEG["NTFY_TOPICO"]=t+"x"  # controle negativo: outro topico nao tem a mensagem
print("controle negativo (topico errado):",p.confirmar_recibo(rid))
