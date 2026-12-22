# Changelog

## 0.5.0

- O plugin passa a se chamar MapHours. Pasta, banco e configurações são mantidos.
- Adicionada seleção entre inglês e português nas configurações, com inglês
  como idioma padrão.
- Com o limite de inatividade ativo, a suspensão do computador não é mais contada
  como trabalho além desse limite.
- Salvar um projeto durante a contagem não descarta mais sessões curtas.
- Uma falha do banco durante a recuperação preserva a sessão para nova tentativa.
- Excluir uma sessão do projeto atual não traz mais o tempo de volta e passa a
  descontar os totais dos dias locais corretos.
- O encerramento de sessões e todas as migrações passam a ser gravados por
  inteiro ou desfeitos por completo.
- A divisão por dia respeita o horário de verão vigente na data da sessão.
- O histórico de um projeto novo só é transferido quando o arquivo é gravado.
- O título do projeto não é mais substituído pelo nome do arquivo.
- Abrir projetos com início automático não cria mais registros vazios.
- Corrigidos o mapa de atividade ao atualizar e as confirmações com marcação HTML.
- Versão mínima declarada do QGIS passa a ser a 3.22.
- Várias janelas do QGIS no mesmo perfil não duplicam mais as sessões.
- Projetos em GeoPackage, PostgreSQL e Oracle têm histórico próprio, sem armazenar
  usuário ou senha.
- Após uma pausa por inatividade, uma mensagem oferece a retomada, que também pode
  ser automática.
- Nova aba de relatório por período, projeto e dia, com exportação para CSV.
- O mapa de atividade usa uma escala azul, legível para pessoas daltônicas.
- Testes automáticos no GitHub para o QGIS 3.22, 3.44 e 4.4.
- As datas seguem o idioma escolhido, com o formato ISO em inglês.

## 0.4.0

- Durações mínimas passam a ser respeitadas também na recuperação após falhas.
- Sessões que atravessam a meia-noite são divididas pelo dia no fuso local.
- Migrações SQLite são transacionais e criam backup versionado antes de alterar
  bancos existentes.
- Registros de recuperação inválidos são preservados para diagnóstico e geram
  aviso sem impedir novas sessões.
- O reset preserva o histórico sem contabilizá-lo no novo total.
- Corrigidos o total da semana atual, a retomada após inatividade, projetos não
  salvos e o comportamento de `Salvar como`.
- Caminhos equivalentes são consolidados, incluindo diferenças de caixa e
  separadores no Windows.
- Indicadores incluem a sessão ativa e passam a atualizar ao vivo.
- A exportação CSV inclui o detalhamento de cada sessão.
- Corrigidas a ordenação numérica de tempos e datas e a precisão do limite de
  inatividade.
- A interface foi traduzida para português e ganhou estados textuais acessíveis
  para execução e pausas.
- O descarregamento remove integralmente barra, widgets, filtros e atalhos.
- Adicionada suíte automatizada para persistência, rastreamento, migrações e UI.
