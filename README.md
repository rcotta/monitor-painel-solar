# Painel solar local

Painel web para acompanhar a geração de energia solar de casa, sem depender da nuvem do fabricante.

Em um único processo Python (só biblioteca padrão, sem dependências externas), o projeto:

1. **Coleta** os dados dos dataloggers Wi-Fi dos inversores (família Solarman/LSW-3), lendo a página `status.html` de cada um a cada N minutos e gravando em SQLite.
2. **Serve um painel web** na rede local com potência atual, curva de potência do dia, produção diária, comparação **produzido x injetado x consumido**, e histórico mensal da CPFL.

## O que o painel mostra

- **Cartões:** potência atual, energia de hoje e total acumulado de cada inversor, mais a soma.
- **Potência ao longo do dia:** gráfico por inversor, com lacunas quando o computador estava desligado.
- **Produção por dia:** últimos 30 dias. Barra clara = dia possivelmente incompleto.
- **Planilha da CPFL:** importa o Relatório GD (.xlsx) e mostra energia injetada e consumida da rede por ciclo de faturamento.
- **Relógio da CPFL:** você digita as leituras do medidor (código 03 = consumo da rede, 103 = injetada) e o painel calcula, entre leituras, produzido, injetado, autoconsumo, % de autoconsumo e consumo da casa.

### Como os números são calculados

```
produzido    = variação do total acumulado dos inversores
autoconsumo  = produzido - injetado
consumo casa = consumo da rede (03) + autoconsumo
```

- A produção vem dos **contadores dos próprios dataloggers**, que continuam contando mesmo com o computador desligado. Desligar o PC não perde energia na contabilidade, só deixa buracos na curva de potência.
- O medidor mostra kWh inteiros: o erro é de até ±1 kWh por leitura. Quanto mais dias entre duas leituras, mais confiável a comparação.
- Se o mesmo ciclo vier em mais de uma planilha da CPFL, **vale a mais recente** (data no nome do arquivo). Se um intervalo das suas leituras coincidir com um ciclo da planilha, **vale a planilha**.

## Requisitos

- Windows (o instalador de serviço usa o Agendador de Tarefas), Python 3.8 ou mais novo.
- Computador na mesma rede dos dataloggers, com IP fixo de preferência.
- Dataloggers configurados no seu Wi-Fi, com **IP reservado no roteador** (reserva de DHCP).

## Setup

### 1. Preparar os dataloggers

1. No app/página do datalogger, configure o Wi-Fi da sua rede (modo STA).
2. No roteador, reserve um IP fixo para cada datalogger (pelo MAC).
3. Confirme no navegador: `http://<ip-do-logger>/status.html` (login padrão `admin`/`admin`; troque a senha). Deve aparecer uma página com valores como `webdata_now_p`.

### 2. Instalar o projeto

```powershell
git clone <url-do-repositorio> monitor-painel-solar
cd monitor-painel-solar
python -m venv .venv
copy config.example.ini config.ini
notepad config.ini
```

Não há `pip install`: o projeto usa só a biblioteca padrão.

### 3. Configurar (`config.ini`)

```ini
[geral]
intervalo_s = 900        ; segundos entre coletas (900 = 15 min)
timeout_s = 10
porta_web = 8080
bind = 0.0.0.0           ; 127.0.0.1 = só neste computador
banco = solar.db

[inversor1]              ; uma seção por datalogger
nome = Inversor 1
host = 192.168.15.11
usuario = admin
senha = admin
```

O `config.ini` guarda senhas e **não vai para o Git**. Depois de mudar qualquer valor, reinicie o painel.

### 4. Testar rodando na mão

```powershell
.\.venv\Scripts\python.exe painel.py
```

Abra `http://localhost:8080`. De outro aparelho: `http://<ip-do-computador>:8080`. Pare com Ctrl+C.

### 5. Instalar como serviço (inicia sozinho)

Em um PowerShell **como Administrador**, na pasta do projeto:

```powershell
Set-ExecutionPolicy -Scope Process Bypass
.\instalar-servico.ps1
```

O script cria a tarefa agendada `PainelSolar`: inicia quando você faz login, sem janela, reinicia se cair, e libera a porta no firewall da rede privada. As mensagens vão para `painel.log`.

| Ação | Comando |
|---|---|
| Reiniciar (depois de mudar o `config.ini` ou o `painel.py`) | `Stop-ScheduledTask PainelSolar; Start-ScheduledTask PainelSolar` |
| Ver estado | `Get-ScheduledTask PainelSolar \| Get-ScheduledTaskInfo` |
| Ver log | `Get-Content painel.log -Tail 20` |
| Remover | `.\instalar-servico.ps1 -Remover` |

## Uso no dia a dia

- **Leitura do relógio:** na seção "Relógio da CPFL", informe data/hora, código 03 e código 103. A produção é preenchida pelo que o painel coletou naquele momento. Se o computador estava desligado, digite o total somado dos dois inversores. Uma vez por semana é suficiente.
- **Planilha da CPFL:** baixe o *Relatório GD* no site da CPFL e envie na seção "Planilha da CPFL". Mantenha o nome original do arquivo (a data de geração está nele). Reenviar é seguro.

## API (JSON)

| Rota | Descrição |
|---|---|
| `GET /api/resumo` | Última leitura de cada inversor e totais |
| `GET /api/potencia?dia=AAAA-MM-DD` | Série de potência do dia |
| `GET /api/diario?dias=30` | Produção por dia |
| `GET /api/ciclos` | Ciclos da CPFL com produção e autoconsumo |
| `GET/POST /api/medidor` | Leituras do relógio e diferenças entre elas |
| `POST /api/medidor/apagar` | Apaga uma leitura do relógio (`{"id": 1}`) |
| `POST /api/cpfl/importar` | Envia o .xlsx (corpo binário, cabeçalho `X-Filename`) |

Os `POST` exigem `Content-Type: application/json`; o de importação exige `application/octet-stream`. Isso impede que outros sites abertos no navegador alterem os dados.

## Estrutura

```
painel.py              coletor + servidor web (único processo)
config.example.ini     modelo de configuração
instalar-servico.ps1   instala/remove a tarefa agendada
solar.db               banco SQLite (criado automaticamente, fora do Git)
```

Tabelas: `leituras` (coleta), `medidor` (leituras do relógio), `ciclos` (planilha da CPFL).

## Segurança e privacidade

- O painel **não tem autenticação**: qualquer aparelho da sua rede local acessa. Não exponha a porta na internet. Use `bind = 127.0.0.1` se quiser só no próprio computador.
- `config.ini`, o banco `.db` e as planilhas da CPFL (nome, endereço, unidade consumidora) ficam fora do Git, conforme o `.gitignore`.
- Troque a senha padrão `admin/admin` dos dataloggers.

## Limitações

- Testado com dataloggers Solarman LSW-3 (firmware MW3_16U / MW3_15U) e microinversores; outros modelos podem expor a página `status.html` com variáveis diferentes.
- A produção por ciclo da CPFL só aparece quando o painel coletava nas duas datas do ciclo (precisão de ±1 dia).
- O instalador agenda a tarefa no login do usuário, não antes dele.

## Licença

[MIT](LICENSE)
