# Carteira de demonstração

Exercício de backend em Python e SQLite: uma API REST transfere saldo fictício de uma conta comum para outra conta ou loja. Uma loja recebe valores, mas não transfere. A implementação é independente e segue o contrato público do [desafio de referência](https://github.com/PicPay/picpay-desafio-backend), sem vínculo com o serviço, uso comercial ou candidatura.

## Rodar localmente

Python 3.12+; não há pacotes para instalar. No PowerShell, a partir desta pasta:

    python -B app.py --demo --db demo.sqlite3 --port 18580 --gateway-port 18581

O servidor e os dois mocks escutam somente em 127.0.0.1. Use outro par de portas livres, se necessário, ou use 0 para o sistema atribuir as portas em modo de demonstração. Para encerrar, Ctrl+C. O SQLite é preservado entre execuções.

Em um **segundo terminal PowerShell**, com um banco vazio e apenas dados fictícios:

    $base = "http://127.0.0.1:18580"
    function Post($path, $body, $headers = @{}) {
      Invoke-RestMethod -Method Post -Uri "$base$path" -ContentType "application/json" -Headers $headers -Body ($body | ConvertTo-Json)
    }
    $ana = Post "/users" @{ name="Ana Demo"; document="00000000001"; email="ana@example.test"; password="demo-password"; kind="common" }
    $loja = Post "/users" @{ name="Loja Demo"; document="00000000000002"; email="loja@example.test"; password="demo-password"; kind="merchant" }
    Post "/users/$($ana.id)/deposit" @{ value="120.00" }
    $payload = @{ payer=$ana.id; payee=$loja.id; value=100.0 }
    Post "/transfer" $payload @{"Idempotency-Key"="demo-1"}
    Post "/transfer" $payload @{"Idempotency-Key"="demo-1"}
    Invoke-RestMethod "$base/users/$($ana.id)"  # 20.00
    Invoke-RestMethod "$base/users/$($loja.id)" # 100.00

O segundo POST retorna o mesmo ID sem débito adicional. Em outro ensaio use outro arquivo SQLite; os documentos e e-mails são únicos no banco.

## Contrato

| Método e rota | Entrada | Resultado |
| --- | --- | --- |
| GET /health | — | 200 com estado da API |
| POST /users | name, document, email, password, kind (common ou merchant) | 201 com ID, tipo e saldo |
| GET /users/{id} | — | 200 com saldo |
| POST /users/{id}/deposit | value | 200 com novo saldo; depósito fictício |
| POST /transfer | payer, payee, value; Idempotency-Key opcional | 201 ou 200 se repetição idêntica |

Valores aceitam número JSON ou texto decimal de até duas casas decimais, são convertidos a inteiros e saem como texto com duas casas. Erros retornam um código estável no campo error: 400 para entrada inválida, 403 para remetente não permitido ou transferência recusada, 404 para carteira inexistente, 409 para conflito de saldo, cadastro ou chave e 503 para dependência indisponível. Documento tem validação de formato, não verificação cadastral; senha é armazenada com salt e scrypt, mas não existe login.

## Escolhas e limites

A consulta GET de autorização fica fora da transação de escrita. Após autorização, BEGIN IMMEDIATE serializa escritas e a API confere de novo os dois saldos. Débito, crédito, comprovante e evento da notificação são confirmados juntos; qualquer falha SQLite reverte o conjunto.

O worker lê o outbox salvo, obtém uma posse temporária sobre o evento e tenta o POST da notificação fora da transação. Falhas voltam à fila com espera exponencial limitada. Se o processo sair depois de o destinatário receber, mas antes de gravar a entrega, o mesmo evento pode ser reenviado: o mock recebe o mesmo Idempotency-Key para deduplicação por um receptor real. Falha do notificador não estorna uma transferência registrada.

O modo sem --demo espera mocks próprios no mesmo loopback e nas rotas /api/v2/authorize (GET) e /api/v1/notify (POST). A autorização deve trazer data.authorization literal true. Links e redirecionamentos externos são recusados; não há uso de provedores reais. O serviço não tem autenticação de clientes nem mecanismos de produção. Não exponha em rede ou alimente com documentos reais. SQLite é adequado para este exercício de instância única: não foi medido sob carga de produção, nem testado em contêiner.

## Testes

    python -B -m unittest -v

Testes de domínio cobrem precisão monetária, cadastro, bloqueio de lojista, autorização, corrida, replay e falha forçada após os saldos terem sido alterados. Testes HTTP sobem a CLI e conectam servidor e mocks por sockets locais, testam autorização indisponível, retry após o banco ser reaberto e concorrência real com clientes HTTP em paralelo.
