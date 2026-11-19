#!/bin/bash
# Despliega el agente, pero solo si pasa su propio control.
#
# Por que existe. El README de evals/ dice que hay que correr `run.py` antes de
# cada `lk agent deploy`, y el 18-11-2026 yo desplegue sin correrlo. Un control
# que depende de que alguien se acuerde no es un control: es una nota.
#
# Uso:  ./desplegar.sh            corre el control y despliega si pasa
#       FORZAR=1 ./desplegar.sh   despliega igualmente, diciendo por que
#       DIAS=30 ./desplegar.sh    mira 30 dias de llamadas en vez de 14
#
# Lo que mide, en este orden y de lo barato a lo caro:
#
#   1. health.py  Llamadas REALES: contesto, y termino el saludo. No cuesta
#                 nada, no llama a ningun modelo. Mira una ventana (14 dias por
#                 defecto) y no la historia entera, porque un fallo de
#                 septiembre ya arreglado bloquearia todos los despliegues para
#                 siempre.
#
#   2. run.py     El cerebro de verdad contra los escenarios guardados, con un
#                 modelo juez. Treinta segundos y unos centimos.
#                 ⚠️ NO HAY NOTA DE CORTE INVENTADA. Se compara con la ultima
#                 vez: si hoy pasan menos casos que la vez anterior, es una
#                 regresion y no se despliega. La marca vive en evals/.marca y
#                 se escribe sola cuando el despliegue sale bien.
set -u

cd "$(dirname "$0")" || exit 1
DIAS="${DIAS:-14}"
MARCA="evals/.marca"
PY="${PY:-python3}"

echo "== 1. Llamadas reales, ultimos $DIAS dias =="
VENTANA=$($PY - "$DIAS" <<'EOF'
import datetime, sys
print((datetime.date.today() - datetime.timedelta(days=int(sys.argv[1]))).isoformat())
EOF
)
if ! $PY evals/health.py --since "$VENTANA"; then
  echo
  echo "El control de llamadas reales ha fallado en los ultimos $DIAS dias."
  if [ "${FORZAR:-0}" != "1" ]; then
    echo "No despliego. Si aun asi quieres: FORZAR=1 ./desplegar.sh"
    exit 1
  fi
  echo "FORZAR=1: sigo de todas formas."
fi

echo
echo "== 2. El cerebro contra los escenarios =="
SALIDA=$($PY evals/run.py 2>&1) || true
echo "$SALIDA" | tail -3
AHORA=$(echo "$SALIDA" | /usr/bin/sed -n 's/^RESULT: \([0-9]*\)\/\([0-9]*\) PASS.*/\1/p' | tail -1)
TOTAL=$(echo "$SALIDA" | /usr/bin/sed -n 's/^RESULT: \([0-9]*\)\/\([0-9]*\) PASS.*/\2/p' | tail -1)

if [ -z "$AHORA" ]; then
  echo "No pude leer el resultado de run.py. No despliego."
  exit 1
fi

ANTES=$(cat "$MARCA" 2>/dev/null || echo "")
if [ -n "$ANTES" ] && [ "$AHORA" -lt "$ANTES" ]; then
  echo
  echo "REGRESION: antes pasaban $ANTES casos y ahora pasan $AHORA de $TOTAL."
  if [ "${FORZAR:-0}" != "1" ]; then
    echo "No despliego. Si aun asi quieres: FORZAR=1 ./desplegar.sh"
    exit 1
  fi
  echo "FORZAR=1: sigo de todas formas."
fi

echo
echo "== 3. Desplegando =="
if ! lk agent deploy; then
  echo "El despliegue ha fallado. La marca no se toca."
  exit 1
fi

# La marca se escribe DESPUES de desplegar bien. Al reves, un despliegue fallido
# subiria el liston para el siguiente sin que nada hubiera mejorado.
echo "$AHORA" > "$MARCA"
echo
echo "Desplegado. Marca guardada: $AHORA de $TOTAL casos."
