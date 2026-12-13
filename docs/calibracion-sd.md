# Calibracion independiente del costo microSD

Esta fase adicional NO forma parte de las 720 corridas principales ni de los
120 B0. Estima parametros del modelo de recuperacion SD con datos distintos
de las observaciones que evaluaran la prediccion del modelo.

## Diseno fijado antes de observar la calibracion

- W=256 MiB y el dataset determinista existente.
- B=4,16,64,256 KiB, cinco repeticiones por B: 20 corridas.
- 2000 accesos uniformes alineados de ocho bytes por corrida.
- Semillas 10001..10005, distintas de las principales 42..51. La misma semilla
  se empareja entre los cuatro B. Independencia de ejecuciones y semillas no
  significa que ninguna direccion pueda coincidir con las de la campana.
- Cache de un solo bloque. Puede haber aciertos consecutivos al mismo bloque;
  se cuentan, pero no se incluyen como observaciones de carga del respaldo.
- Cache inicialmente vacia, metricas activas y O_DIRECT obligatorio.
- Orden aleatorio guardado, semilla de orden 20261212.
- Misma version del cliente C y de las dependencias del controlador principal.

La variable ajustada es latency_backend_mean_ns: media de las recuperaciones
efectivamente realizadas, condicionada a fallos de cache. No se ajusta al
tiempo total del proceso ni al promedio que mezcla aciertos y fallos.

## Modelo

T_SD(B) = alpha + beta*B.

OLS sin ponderacion: cada media de corrida tiene un peso. alpha se expresa en
ns y beta en ns/byte. Si beta>0, el ancho de banda efectivo es 1e9/beta bytes/s.
alpha es un costo fijo efectivo del camino de lectura, no un seek mecanico:
la microSD es flash. El callback incluye costos de software y sistema operativo.
O_DIRECT evita el page cache de archivos en esta lectura; no elimina las
caches internas del dispositivo ni todos los demas costos.

Se guardan los coeficientes sin forzar positividad. Si alpha es negativo o
beta<=0, se conserva la calibracion y se marca que la interpretacion fisica
del modelo no es adecuada. No repetir o seleccionar semillas hasta conseguir
parametros deseados. El R2 y MAPE de ajuste dentro de la calibracion NO son la
evaluacion independiente de AMAT ni demuestran el criterio MAPE<=15%.

## Controles y archivos

Reutiliza el monitor de entorno (performance, Wi-Fi sin ahorro, temperatura,
throttling y actividad global de swap), GNU time y validadores existentes.
Las referencias sinteticas independientes comprueban checksum y huella. Los
CSV individuales son cortos: 40000 filas en total, aproximadamente, frente a
los millones por corrida secuencial que evitamos exportar en la campana.
Recalcula medias, sumas y percentiles desde esos CSV para validar cada resumen.

Se comprueba el dataset por tamano y SHA256, el binario contra la identidad de
la campana completa y los hashes de los helpers. La calibracion guarda hashes
y copia de su propio plan. No modifica el binario, el plan principal ni sus
resultados. Usa un bloqueo sobre la campana para impedir otro controlador a
la vez; no ejecutar otras cargas grandes o Git durante las lecturas SD.

Antes de cada proceso SD se llama os.sync fuera del tiempo medido para vaciar
escrituras pendientes, incluidas las de las referencias/registros. Los registros
del monitor siguen teniendo el mismo pequeno costo que en la campana original.
El controlador no necesita ping, iperf ni el servidor remoto para estas lecturas:
es una calibracion local, aunque conviene mantener SSH estable o usar tmux.

Salida separada: results/calibration-sd-v1. Contiene calibration.json, sessions,
references, runs con cada intento, summary.csv y model.json. Se conserva toda
la evidencia original, incluidos errores, sin reemplazar intentos anteriores.
Un fallo detiene la calibracion. --resume verifica hashes y conserva exitos.
Un corte abrupto con status=running requiere revision antes de recuperar.

## Uso

```bash
python3 tests/test_sd_calibration.py
python3 scripts/calibrate_sd.py
```

La segunda orden es una vista previa, sin mediciones. Para ejecutar:

```bash
python3 scripts/calibrate_sd.py --execute
```

Reanudacion despues de un error revisado:

```bash
python3 scripts/calibrate_sd.py --execute --resume
```

Se espera 20/20 y model.json. Un ajuste con parametros no fisicos se informa
sin ocultar o rechazar las mediciones correctas. El modelo se evaluara despues
contra los resultados principales conservados, con alcance y limitaciones
documentados. La calibracion de una fecha posterior no prueba que la microSD
tuviera condiciones identicas en todas las jornadas: conservar timestamps y
examinar esa posible deriva en la interpretacion.
