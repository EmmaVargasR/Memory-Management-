# Ejecutor de lotes piloto

Este modulo ejecuta una seleccion pequena del borrador de 720 corridas.
No convierte automaticamente ese borrador en la campana final. Por defecto
selecciona solo uniforme, ambos respaldos, B=256 KiB, cache=32 MiB, repeticion 1
(semilla 42), con 1000 accesos por corrida. Es un par de pilotos, no dos de las
720 mediciones finales. El CSV resumen y los IDs lo identifican como piloto.
El limite de este comando es 10000 accesos por corrida y un solo B a la vez.

## Preparacion

Se ejecuta en la Raspberry ARM64, desde la raiz del repositorio. Necesita
build/client normal, GNU time (/usr/bin/time), iw, vcgencmd, el dataset de
256 MiB y el servidor/tunel para el bloque elegido. No cambia governors,
Wi-Fi, archivos de datos ni servicios. Comprueba en cada inicio de lote y
antes/durante/despues de cada proceso:

- Todas las politicas CPUFreq presentes en performance.
- Wi-Fi wlan0 con Power save: off.
- Temperatura menor de 80 C y mascara get_throttled igual a cero.
- Contadores pswpin/pswpout del sistema sin cambios durante cada proceso.

La comprobacion de get_throttled es conservadora: rechaza tambien indicadores
historicos, no afirma que un bit historico sea una incidencia activa. No borra
esos indicadores para conseguir una corrida aceptada. El muestreo es de 1 s,
mas los extremos; no garantiza detectar cada pico de temperatura mas corto.
Los comandos de monitorizacion agregan carga del sistema, con la misma politica
en ambos respaldos. Queda registrada en el manifiesto y la telemetria.

Se comprueba el tamano del dataset y se registra SHA256 completo. Ademas, para
cada patron/semilla/N se ejecuta una referencia sintetica del mismo generador,
con B=4096 y cache pequena. Las pruebas anteriores establecen que la traza y
checksum son independientes de B y cache. Los dos respaldos deben coincidir
con esa referencia. La referencia no se incluye en tiempos ni filas medidas.

## Vista previa (sin ejecutar)

```bash
make test-batch
python3 scripts/run_experiment_batch.py \
  --plan build/planes/plan-256m-01/plan.json \
  --block-size 262144 --cache-size 33554432 \
  --patterns uniform --backends sd tcp --accesses 1000 \
  --tcp-port 18092
```

Debe anunciar exactamente dos corridas y terminar con "Solo vista previa".
El puerto 18092 corresponde al tunel con sesion ya probado, reenviado al
servidor en el contenedor. El servidor debe tener B=262144 y W=268435456.
Sin --tcp-port se usaria el puerto propuesto por el plan (18104 para este B),
que todavia no esta preparado en las sesiones actuales.

## Ejecutar el lote

```bash
python3 scripts/run_experiment_batch.py \
  --plan build/planes/plan-256m-01/plan.json \
  --block-size 262144 --cache-size 33554432 \
  --patterns uniform --backends sd tcp --accesses 1000 \
  --tcp-port 18092 --output-dir results/pilots/piloto-256k-01 \
  --execute
```

El directorio debe ser nuevo. Los procesos se ejecutan uno a la vez en el
orden guardado en el plan. Para mostrar otras cargas en un futuro piloto,
--patterns puede incluir sequential uniform zipf (hasta seis corridas).
Una ventana secuencial corta no recorre W entero: este piloto sirve para
verificar el controlador y presupuestar, no declara estado estable ni una
comparacion final de las presiones de cache.

## Archivos

- batch.json: copia del plan, seleccion piloto, identidades y hashes de binario,
  ejecutor, dependencias y datos. El modo de tunel se declara; no se inspecciona
  automaticamente el proceso SSH para certificar sus argumentos.
- sessions/: condiciones y commit observados en cada inicio/reanudacion.
- references/: referencias sinteticas, con sus intentos y salidas originales.
- runs/<ID>/attempt-001/: stdout.txt, stderr.txt, resources.txt, latencies.csv,
  preflight.json, environment.jsonl y status.json.
- summary.csv: una fila por intento, incluyendo fallidos. La columna status
  debe ser ok para utilizarlo como piloto valido. purpose indica pilot_only.

El tiempo del bucle es elapsed_seconds del cliente. wall_seconds es el tiempo
del proceso completo observado por Python, sin comprobaciones previas/posteriores.
GNU time registra tambien tiempo de pared, CPU y max_rss_kib (Linux: KiB).
Las latencias se conservan en ns. El controlador verifica los conteos, cargas,
checksum y huella, y recalcula medias/percentiles desde el CSV individual.
No mide aun RTT/iperf antes de cada lote: se conservan como referencia las
calibraciones incluidas en el plan. Esa automatizacion falta para la campana.

## Fallos y reanudacion

Al primer error se detiene el lote, conserva archivos y devuelve estado 1.
Ctrl+C, SIGTERM o SIGHUP intentan detener el grupo del proceso que se acaba de
crear y registrar interrupted; el comando devuelve 130. Solo se detienen hijos
creados por este ejecutor. Ninguna corrida valida se repite automaticamente.

Para reanudar usa la misma orden de ejecucion, con la misma salida, mas --resume.
Se verifican manifiesto, binario, codigo, calibraciones del plan y hashes de
resultados ya aceptados. Los validos se conservan. Un intento fallido/interrumpido
recibe attempt-002 al reintentarse: attempt-001 queda intacto en el resumen.
El reintento es explicito al pedir --resume, no una seleccion automatica de los
tiempos mas favorables. Los fallos ambientales siguen siendo evidencia.

SIGKILL o perdida de energia no permiten ejecutar limpieza. Si quedo status=running,
el programa bloquea la reanudacion automatica y pide revisar procesos antes de
recuperar el lote. No elimina locks por PID ni mata procesos ajenos. El bloqueo
del sistema operativo se libera al salir; excluye dos escritores simultaneos.

La reanudacion no mantiene encendidos los equipos ni reconstruye un tunel caido.
Hay que restablecer primero servidor, tunel y condiciones. Si cambia el binario,
el plan o el ejecutor, crear otra version del lote; nunca editar evidencia
previa para forzar una continuacion. Toda ejecucion exitosa escribe su resumen.

## Pruebas

make test-batch ejecuta pruebas portables con procesos cliente/time ficticios
que producen datos inventados de fixture, nunca mediciones. Comprueban controles,
seleccion, referencias, archivos, errores, bloqueo, cancelacion, timeout,
reanudacion y no sobrescritura. Tambien lanzan procesos de espera reales para
comprobar que la cancelacion y el control de temperatura terminan al hijo.
El funcionamiento con el cliente C y sensores reales se confirma en la Raspberry
con el lote pequeno. El cliente, cache, protocolo y generador C no se modifican.
