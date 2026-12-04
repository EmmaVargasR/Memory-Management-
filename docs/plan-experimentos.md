# Plan factorial de experimentos (borrador)

El generador enumera las 72 configuraciones principales y sus 10 repeticiones:

| Factor | Valores |
| --- | --- |
| Working set | 268435456 bytes = 256 MiB |
| Bloque | 4096, 16384, 65536, 262144 bytes |
| Cache de payload | 33554432, 67108864, 134217728 bytes |
| Cache / working set | 0.125, 0.25, 0.5 |
| Patron | sequential, uniform, zipf |
| Respaldo | sd, tcp |
| Repeticiones por configuracion | 10 |

Los datos de usuario mantienen el patron byte(A)=A%251. La cache empieza vacia
y las metricas permanecen activadas. B0 es un conjunto de referencias adicional,
pendiente de programar por separado; no se cuenta dentro de las 720 corridas.

## Reproducibilidad

La repeticion 1 usa semilla 42, la 2 usa 43, hasta la 10 con semilla 51.
La misma semilla de repeticion se comparte entre todas las configuraciones.
Con W, patron, numero de accesos y theta iguales, las direcciones solicitadas
seran comparables al cambiar bloque, capacidad y respaldo. No se cambia theta
segun la semilla o la configuracion: se toma del JSON Zipf calibrado de 256 MiB.

La semilla de ordenamiento es independiente de las semillas de las cargas.
Por defecto tambien vale 42. Se mezclan las 720 corridas completas, incluidos
respaldos y tamanos de bloque. Se guarda el orden y la version de Python;
para reproducirlo entre entornos usar la lista guardada, en vez de depender
de que futuras versiones implementen shuffle del mismo modo.

El plan guarda copias de los dos JSON de calibracion y el SHA256 de sus archivos
de entrada. Son referencias iniciales: no prueban que la red mantenga esas
condiciones durante toda la campana. Habra que renovar las mediciones por lote.
La latencia de la operacion minima incluye software y SSH; no es RTT fisico puro.
bits/s y bytes/s se validan por separado para evitar errores de unidades.

## Estado pendiente de revision

El archivo tiene status=draft y execution_enabled=false. El generador nunca
abre sockets, lanza clientes, inicia servidores ni cambia el sistema.
accesses se deja en null (celda vacia en CSV). No es cero ni un valor por defecto.

Antes de ejecutar falta definir los accesos por patron, con una cantidad fija
entre sus configuraciones comparables. Una vuelta secuencial completa exige
33554432 lecturas de 8 bytes. Con 200000 lecturas solo se recorren 1600000 bytes,
lo que no explora la presion de todas las capacidades propuestas.

Tambien falta presupuestar memoria de las muestras, memoria temporal de los
percentiles y volumen de CSV individuales. El cliente actual guarda muestras
exactas; no se debe lanzar una corrida grande sin comprobar su costo. El plan
no declara que las corridas sean de estado estable: conservan los fallos frios.

El controlador posterior debera comprobar datos/binarios, temperaturas durante
la ejecucion, throttling, CPU performance y Wi-Fi sin ahorro, registrar fallos
y permitir reanudar sin sobrescribir ni sustituir resultados silenciosamente.
Ninguno de esos controles queda implementado por generar este borrador.

## Servicios TCP propuestos, aun no iniciados

El orden aleatorio mezcla B. Un unico servidor con B fijo no puede atender
todas las configuraciones sin reconfiguracion. Por eso se proponen cuatro
servidores, uno por B, y cuatro forwards dentro de una misma conexion SSH con
sesion. No se ejecutarian dos corridas a la vez.

| B (bytes) | Puerto en contenedor | Puerto local Raspberry |
| --- | --- | --- |
| 4096 | 18101 | 18101 |
| 16384 | 18102 | 18102 |
| 65536 | 18103 | 18103 |
| 262144 | 18104 | 18104 |

Cada servidor contiene W=256 MiB; entre los cuatro requieren 1 GiB de payload
en el contenedor, mas metadatos y recursos del sistema. Habra que revisar
disponibilidad y puertos al preparar el controlador. Estos puertos son una
propuesta del plan: no sustituyen al tunel de calibracion actual en 18092.

## Uso

```bash
make test-plan
python3 scripts/generate_experiment_plan.py \
  --zipf-config configs/zipf-256m.json \
  --remote-calibration configs/calibracion-remota-y0gmh_bz.json \
  --shuffle-seed 42 \
  --output-dir build/planes/plan-256m-01
```

Se crean plan.json y corridas.csv en un directorio nuevo. Un directorio ya
existente se rechaza sin modificarlo. Si se genera otra version, usar otro
nombre y conservar el orden original. Para revisar el comienzo de la tabla:

```bash
head -n 6 build/planes/plan-256m-01/corridas.csv
```

Las pruebas cubren el factorial completo, las 10 repeticiones, semillas
emparejadas, orden repetible, capacidades/divisibilidad, theta, servicios,
validacion de calibraciones, unidades, hashes, JSON/CSV y no sobrescritura.
No requieren Raspberry, red ni ejecutables C. make test las incorpora a las
suites anteriores sin modificar su comportamiento.
