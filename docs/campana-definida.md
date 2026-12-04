# Ventanas de medicion y plan con accesos definidos

Este modulo transforma una copia validada del borrador original sin modificarlo.
No ejecuta programas C, no abre sockets y no habilita la campana. La version
experiment-schedule-v2 es incompatible deliberadamente con el ejecutor piloto.
Conserva las 72 configuraciones, diez repeticiones, semillas y orden principal.

## Accesos y comparabilidad

Secuencial: 67108864 lecturas de ocho bytes, dos vueltas completas sobre 256 MiB.
Las capacidades principales son menores que W; cada visita secuencial a un
bloque necesita cargarlo, y las lecturas restantes de ese bloque son aciertos.
La falta de sensibilidad de esta traza a la capacidad es una prediccion del
patron, no un motivo para alterar los resultados.

Uniforme y Zipf: N=4*(W/B), es decir 262144, 65536, 16384 y 4096 solicitudes
para bloques de 4, 16, 64 y 256 KiB. Es un cambio explicito respecto del
borrador, que proponia un N comun entre tamanos y aun no lo habia fijado.
N es identico entre las presiones y respaldos de un mismo B/patron/repeticion.
El generador no cambia: las trazas de diferentes B comparten el prefijo de la
secuencia sembrada, pero tienen longitudes distintas y hashes completos distintos.
Se comparan medias y percentiles por acceso, no tiempos totales entre B.

Cuatro solicitudes uniformes por bloque alcanzan aproximadamente 98% de los
bloques en esperanza: 1-(1-1/M)^(4M), M=W/B. No garantiza la cobertura exacta.
Para Zipf esta cantidad no garantiza llenar todas las caches. Hay que observar
fallos, expulsiones y ocupacion; no afirmar saturacion si no ocurre. No es un
experimento de estado estable: se incluye la fase de cache inicialmente vacia.

## B0 adicional

120 referencias: cuatro B, tres patrones y diez semillas. Backend synthetic,
cache=working set, --baseline b0. El calentamiento queda fuera de la medicion.
La fase medida requiere cero fallos, errores, expulsiones e I/O del respaldo.
No se repiten por medio ni presion porque durante la medicion son RAM completa.
El orden de referencias deriva del orden original filtrado; el controlador final
debera registrar su intercalacion o sesiones y permitir evaluar deriva temporal.

## Memoria y almacenamiento

Las metricas siguen activas y los percentiles siguen siendo exactos. Se conserva
la implementacion C actual, que guarda todas las latencias en RAM. No exportar
el CSV por acceso de las corridas completas: solo resumen, salida de errores,
recursos, telemetria, manifiesto y estados. Los CSV cortos del piloto se conservan
como evidencia de validacion. No se cambia silenciosamente a muestreo estadistico.

Modelo de memoria: 24*N bytes de muestras + 8*N del arreglo de ordenacion +
8*N supuestos para memoria temporal de qsort + cache + bitmap de cache/8 +
64 MiB de margen para metadatos/proceso. Depende de ABI ARM64 y libc; NO es un
limite garantizado. Maximo modelado: principal 2768 MiB; B0 2912 MiB.
Antes de ejecutar se debe perfilar un secuencial completo principal y B0,
medir RSS real y comprobar pswpin/pswpout. Solo un proceso cliente a la vez.
No ejecutar el plan por el mero hecho de que MemAvailable supere el modelo.

## Tiempo

presupuesto.json presenta exclusivamente un escenario de servicio TCP basado
en la calibracion inicial: operacion minima efectiva + B/ancho de banda.
Para uniforme/Zipf supone que todas las solicitudes fallan; para secuencial
cuenta las visitas reales a bloques. No usa una tasa de fallos deseada como
si fuese una medicion. La latencia minima incluye software/SSH, no RTT fisico.

No es el tiempo total, limite superior ni promesa de fecha. Excluye SD, B0,
generacion, accesos acertados, ordenacion, arranques, controles, reintentos y
deriva de red. Un unico piloto SD de 4 KiB no caracteriza los demas bloques.
Se necesita presupuesto empirico actualizado y lotes reanudables. MAPE<=15%
es un criterio de evaluacion; no ajustar resultados para forzar su cumplimiento.

Faltan el controlador final (resumen sin CSV masivo, grandes N, B0, reanudacion),
los cuatro servicios y forwards, controles durante corridas y ping/iperf antes
de cada lote, calibracion independiente de microSD y el analisis estadistico.

## Uso

```bash
make test-final-plan
python3 scripts/finalize_experiment_plan.py \
  --draft build/planes/plan-256m-01/plan.json \
  --output-dir configs/campana-256m-v1
```

La salida debe ser nueva; un directorio existente se rechaza. Produce plan.json,
corridas.csv (720), baselines-b0.csv (120) y presupuesto.json. La fuente completa
y su SHA256 quedan incluidos en el manifiesto. El estado indica accesos fijados
y ejecucion pendiente; execution_enabled sigue siendo false.
