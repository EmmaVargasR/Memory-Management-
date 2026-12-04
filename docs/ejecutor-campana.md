# Controlador de campana en lotes

Lee exclusivamente el plan congelado experiment-schedule-v2. Verifica que la
matriz original completa y la politica de cantidades no hayan cambiado. No
modifica el plan. Por defecto solo muestra una vista previa; --execute pide
ejecutar un lote una vez superados los controles de ejecucion.

El execution_enabled=false del archivo fuente describe su estado de
planificacion. La habilitacion del lote se registra separadamente en
campaign.json, tras una orden explicita --execute y los controles de este
controlador. El generador del plan sigue sin poder ejecutar nada.

## Orden, cantidades y referencias

Se mantiene el orden de las 720 corridas principales. Antes de la primera
corrida de cada combinacion B/patron/repeticion se inserta su B0: 120 referencias
adicionales, 840 trabajos en total. Este orden ampliado queda guardado completo.
B0 no cambia el orden relativo de las corridas principales. Todos los trabajos
se ejecutan en serie; no iniciar otro ensayo en paralelo durante la campana.

Las cantidades son exactamente las del plan: dos vueltas secuenciales completas
y cuatro solicitudes por bloque del conjunto de trabajo para uniforme/Zipf.
No se ofrecen opciones para recortarlas al ejecutar. Las ventanas incluyen
fallos frios; no se declaran de estado estable. Las trazas de distinta longitud
entre B se comparan por acceso, no por tiempo total o hash completo.

Se conservan todas las latencias en memoria en el cliente C y se calculan sus
percentiles exactos. NO se exporta --latency-csv en corridas completas. Se guardan
salidas y resumenes del cliente, errores, GNU time, telemetria y estado de cada
intento. Los CSV cortos del piloto siguen siendo evidencia independiente de
validacion de la implementacion de agregacion. Los percentiles completos se
validan internamente por sumas, poblaciones, orden y las pruebas previas del C;
no se afirma haberlos recalculado desde muestras individuales exportadas.

Antes de cada patron/semilla/N/W/theta se guarda una referencia sintetica con
metricas apagadas y cache pequena para comprobar checksum y huella. No cuenta
como corrida medida ni como B0. Se reutiliza si su identidad y evidencia siguen
intactas. Cada B0 usa synthetic, cache=W y calentamiento excluido de la medicion;
durante la fase medida exige cero fallos, expulsiones y solicitudes al respaldo.

## Requisitos

En Raspberry ARM64, en la raiz del proyecto:

- build/client normal, GNU time, ping, iperf3, iw, vcgencmd.
- Dataset de 256 MiB, SHA256 e74b733aab68cac88359c276fa9b22abd29f1cbe86597829185009b8035c1635.
- Los dos perfiles completos guardados en results/raw/perfiles-memoria.
- Servicios B=4096/16384/65536/262144, W=268435456, con forwards locales
  18101/18102/18103/18104 a sus puertos correspondientes del contenedor.
- iperf3 servidor en el contenedor puerto 18087 y forward local 18094 hacia el;
  ping al host publicado 172.20.9.55.
- CPU performance, Wi-Fi power save off, temperatura menor de 80 C,
  mascara throttled cero (incluye bits historicos), sin actividad de swap.

El comando no modifica governors, servicios, tuneles ni datos. Rechaza el
dataset si su contenido/tamano cambia. Registra hashes de binario, codigo,
dependencias, plan, perfiles y resultados. Actualizar alguno exige preservar la
campana anterior y usar otra salida, no mezclar binarios silenciosamente.

## Calibracion y controles por lote

Cada inicio/reanudacion con trabajos pendientes ejecuta ping (10 solicitudes)
e iperf3 inverso, un flujo, 10 s medidos y 2 s omitidos. Rechaza perdida de
paquetes y ancho de banda invalido. Conserva salidas originales y JSON de
calibracion. Se mide fuera de los procesos cliente; no se ejecuta iperf mientras
un cliente realiza una corrida. La calibracion tiene un timeout de 60 s por
comando. Una falla conserva el lote como fallido sin empezar mediciones.

Ping mide ICMP al host publicado, no RTT de aplicacion al contenedor. iperf
incluye SSH. No sustituirlos por latencia de una operacion minima sin distinguir
sus alcances. La calibracion inicial de operacion minima sigue incluida en el
plan. La calibracion independiente del modelo microSD y el analisis AMAT/MAPE
quedan para la fase de analisis; no se promete MAPE<=15% antes de observar datos.

Reutiliza el monitor ya probado: comprueba entorno antes/durante/despues (1 s),
detiene su propio grupo de procesos si detecta swap o condiciones invalidas y
registra el error. No garantiza detectar picos mas cortos que el muestreo.
Antes de cada referencia/trabajo exige MemAvailable mayor que el modelo del
trabajo mas 128 MiB; el modelo no es una cota garantizada, por eso se monitoriza
swap y se exigen perfiles completos previos. No vaciar caches del kernel ni
desactivar swap para ocultar problemas.

## Uso paso a paso

```bash
make test-campaign
python3 scripts/run_campaign.py
```

La segunda orden solo muestra dos trabajos futuros. Para el primer lote:

```bash
python3 scripts/run_campaign.py --execute --max-runs 2 --max-minutes 30
```

La salida nueva predeterminada es results/campaign-256m-v1. Para continuar el
mismo resultado, agregar --resume:

```bash
python3 scripts/run_campaign.py --execute --resume --max-runs 6 --max-minutes 60
```

--max-runs cuenta trabajos NUEVOS validos del lote, incluidos B0. Los ya validos
no se repiten. --max-minutes es un limite suave para INICIAR otra corrida, no una
hora de desconexion garantizada; la referencia/corrida iniciada puede continuar.
El timeout por proceso es 1800 s (configurable hasta 7200). Para salir de la
universidad, interrumpir con Ctrl+C y esperar el mensaje de cierre antes de
cerrar terminales. Solo el intento interrumpido se repetira despues.

Al primer fallo se detiene; cada intento conserva su carpeta. Al reanudar se
comprueban hashes de evidencia y metadatos; un estado running dejado por corte
de energia/SIGKILL requiere comprobar procesos viejos antes de recuperacion.
El bloqueo impide dos escritores sobre la misma salida. No proporciona un
bloqueo global contra ensayos en otro directorio o proyecto.

## Resultados

- campaign.json: plan fuente, orden ampliado, identidades y habilitacion explicita.
- sessions/attempt-*/: entorno, ping, iperf, network.json y estado con hashes.
- references/: referencias sinteticas y evidencia.
- runs/<ID>/attempt-*/: stdout, stderr, resources, environment, preflight y status.
- summary.csv: una fila por intento, incluidos los fallidos; todas las metricas
  publicadas por C, incluida utilizacion, percentiles y contadores de calentamiento.

Usar solo status=ok para estadisticas finales. Separar purpose=baseline_b0 de
main_experiment: completar 840 trabajos significa 720 principales y 120 B0.
Contar IDs validos unicos, no filas (puede haber reintentos). elapsed_seconds es
el bucle; wall_seconds incluye proceso completo, preparacion y ordenacion.
max_rss_kib corresponde a GNU time en Linux, en KiB. El controlador conserva las
unidades originales. Aun faltan las corridas reales y el analisis estadistico.
