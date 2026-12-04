# Percentiles exactos con memoria temporal acotada

## Motivo

La primera campana se detuvo en B0 secuencial B=16 KiB: los contadores globales
pswpout aumentaron 2113 paginas y pswpin cinco paginas. El monitor termino el
grupo de procesos y conservo diez trabajos validos y el intento fallido. Los
contadores son del sistema completo, no prueban que esas paginas pertenecieran
al cliente. La temperatura y las banderas termicas eran normales. Un perfil
anterior sin swap no garantizaba que todas las ejecuciones posteriores lo fueran.

Con N=67108864 y ABI ARM64, las muestras ocupan 1536 MiB, y el arreglo de trabajo
uint64 ocupa otros 512 MiB. La implementacion de qsort de glibc consultada puede
reservar memoria proporcional al arreglo que ordena: otros 512 MiB en ese caso.
La cache B0 usa 256 MiB de payload mas bitmap y metadatos. Esto hace plausible
la presion de memoria durante el resumen, pero no identifica por si solo el
punto exacto del incidente. Fuente primaria:
https://sourceware.org/pipermail/glibc-cvs/2024q1/083895.html

## Cambio

Solo cambia el resumen posterior a la medicion. No cambia el generador,
la cantidad de accesos, el almacenamiento de muestras, las lecturas, la cache,
el backend ni la definicion de media o percentiles. Se conserva el arreglo
explicito de 8*N bytes y se reemplaza qsort por seleccion radix exacta sobre
uint64_t. Cada seleccion usa un histograma fijo de 256 contadores size_t
(2 KiB en ARM64); no solicita otro arreglo proporcional a N ni usa recursion.

Para cada rango se cuentan los bytes significativos y se elige la cubeta que
contiene el rango buscado. Se particiona el arreglo en el mismo lugar mediante
intercambios y se repite con el byte siguiente. Se omiten los bytes superiores
comunes al minimo y maximo. Cada seleccion termina en un maximo de ocho pasos.
El arreglo conserva todos sus valores, por lo que se puede seleccionar p50,
p95 y p99 sucesivamente. Las muestras originales nunca se modifican.

Los rangos siguen siendo ceil(N*p/100)-1. No hay redondeo a bins de histograma:
al terminar se obtiene el valor uint64 exacto de la observacion correspondiente.
La media se calcula sobre todas las observaciones, en el mismo orden anterior.
Minimo y maximo se obtienen al recorrer las muestras. No se submuestrea ninguna
latencia ni se apagan las metricas.

## Verificacion y recuperacion

Se amplian las pruebas C con un oraculo independiente basado en ordenar arreglos
pequenos. Cubren grupos de aciertos/fallos/backend, duplicados, ceros, UINT64_MAX,
secuencias ascendentes/descendentes, valores de 64 bits, prefijos comunes,
tamanos pequenos y fronteras de los rangos p95/p99. Comprueban tambien que las
muestras originales no se alteren. Ejecutar en la Raspberry:

```bash
make test-metrics test-metrics-ubsan
```

Despues hay que repetir el perfil completo B0 con este binario, comprobar RSS
y ausencia de actividad de swap, y guardar la nueva evidencia. La reduccion
esperada del pico de memoria es aproximadamente 512 MiB respecto de la ruta
qsort de glibc que solicita un arreglo adicional; no es una garantia de RSS ni
de ausencia de swap. No cambiar swappiness, apagar swap ni debilitar el monitor
para forzar la aceptacion.

El plan original modela memoria conservadoramente incluyendo un arreglo de
ordenacion de libc. No se cambia silenciosamente esa politica ni sus cantidades;
seguira siendo una sobreestimacion para la nueva implementacion. El campo
latency_summary_scratch_bytes sigue describiendo el arreglo explicito de 8*N.

El binario cambia: no reanudar results/campaign-256m-v1 con el nuevo ejecutable.
El controlador debe rechazar esa mezcla por SHA256. Preservar la campana vieja
y sus diez resultados como evidencia de una version anterior, y usar una
campana con salida nueva tras validar el perfil. No modificar los hashes
guardados para aparentar continuidad ni contar el intento fallido como valido.
Las nuevas mediciones principales deben usar una sola version del binario.
