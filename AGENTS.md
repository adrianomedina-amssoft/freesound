# Fluxo Git

Antes de editar, confirme a branch com `git branch --show-current`. Mantenha apenas `dev` e `main` permanentes. Desenvolva, documente, teste, homologue e faça revisão independente e meta-review em `dev`. Preserve as verificações de segurança e os testes do projeto. Revise o índice e execute Gitleaks com mascaramento antes de cada commit e nos commits de saída antes do push.

Reserve `main` para compilação, empacotamento, assinatura e publicação de revisões aprovadas. Nunca edite ou crie commits nela. Após validar e enviar `dev`, promova com `git switch main` e `git merge --ff-only dev`. Se houver divergência, reconcilie em `dev` e repita as validações. Envie explicitamente a branch, confira o mesmo SHA aprovado nas quatro referências e volte à `dev`. Push não autoriza assinatura, publicação ou deploy.

Não reescreva histórico nem force pushes. Arquive pontas antigas com tags `archive/` somente em remoto privado e confirme os hashes antes de remover branches. Nunca envie credenciais, arquivos privados ou tags de recuperação ao repositório público.
