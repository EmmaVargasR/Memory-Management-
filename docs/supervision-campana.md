# Supervision de lotes calibrados

supervise_campaign.py encadena el ejecutor de campana existente sin modificar
su codigo, el binario C, el plan ni la identidad de los resultados ya guardados.
No instala tareas programadas ni servicios. Debe permanecer en una terminal
de la Raspberry y necesita que sigan disponibles ambos nodos y el tunel SSH.

## Preparacion

Esperar a que termine el lote manual actual. No iniciar dos controladores.
El bloqueo del trabajador impide escribir simultaneamente en la misma campana;
ademas el supervisor bloquea otra supervision de este proyecto mediante
build/manual/campaign-supervisor-lock. Ningun bloqueo convierte un ensayo
paralelo sobre otros directorios en una medicion valida.

La campana debe existir y contener campaign.json con 840 IDs distintos y un
summary.csv valido. El supervisor cuenta exitos unicos, no filas de intentos.
Rechaza una salida de piloto o una tabla con IDs ajenos a su manifiesto. Las
verificaciones de contenido, binario y hashes las realiza de nuevo run_campaign
en cada lote, igual que los controles de CPU, Wi-Fi, temperatura y swap.

## Pruebas y vista previa

```bash
python3 tests/test_supervisor.py
python3 scripts/supervise_campaign.py --hours 6
```

La vista previa no crea archivos ni ejecuta lotes. La salida predeterminada
es results/campaign-256m-radix-v1, no la campana previa al ajuste de memoria.
Si se necesita otra salida existente, indicarla con --output-dir.

## Ejecucion

```bash
python3 scripts/supervise_campaign.py --execute --hours 6
```

Llama repetidamente a:

```text
python3 scripts/run_campaign.py --execute --resume
  --output-dir results/campaign-256m-radix-v1
  --max-runs 840 --max-minutes 30
```

Cada lote repite ping e iperf y reanuda solo trabajos pendientes. Los 840 son
el maximo de trabajos nuevos permitido por una llamada, no la cantidad que
se obliga a ejecutar: el limite de tiempo del lote y los pendientes mandan.
Con menos tiempo restante se acorta el limite del siguiente lote. No se inicia
otro cuando queda menos de un minuto del presupuesto de la supervision.

El presupuesto de seis horas es SUAVE para iniciar lotes, no una garantia de
finalizacion en seis horas. El ultimo trabajo o referencia puede continuar;
el trabajador conserva su timeout de 30 min por proceso, mas preparacion y
calibracion. Reservar margen antes de salir de la universidad. --lot-minutes
permite cambiar el tamano del lote (1..60); el valor predeterminado es 30.
--hours admite valores positivos hasta 12. No supone ejecucion nocturna.

El supervisor se detiene al completar 840 trabajos, agotar el presupuesto,
recibir una interrupcion, recibir error del trabajador o encontrar un lote sin
progreso. NO reintenta automaticamente un fallo ni relaja los controles para
seguir. Un trabajo interrumpido mantiene el tratamiento original de intentos.

## Interrupciones y evidencia

Ctrl+C solicita al trabajador que termine y conserve el intento; esperar a
que regrese el indicador antes de cerrar los tuneles o la computadora. El
supervisor reenvia SIGINT/SIGTERM/SIGHUP a su propio trabajador. Este conserva
el manejo probado de su grupo de procesos cliente/GNU time. No se usa SIGKILL
para aparentar un cierre ordenado ni se cierra un proceso ajeno.

Se crea supervision/attempt-NNN/report.json, separado de los status.json del
trabajador. Registra SHA256 del supervisor, presupuesto, lotes terminados,
codigos de salida y progreso unico. No cambia los manifiestos anteriores ni
sus hashes. Los reportes y las corridas se guardan localmente; los respaldos
GitHub siguen siendo checkpoints explicitos al terminar la supervision.

Una perdida abrupta de energia no permite ejecutar la limpieza: se conserva
el protocolo del trabajador para revisar estados running y procesos antes de
recuperar. La supervision no mantiene conectividad cuando desaparece la red.
Mantener la computadora despierta y el tunel abierto; estudiar en Windows no
requiere ejecutar cargas adicionales en la Raspberry o el contenedor.
