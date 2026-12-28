# Catalogue belge des médicaments, version compacte

Base SQLite préparée chaque semaine depuis l'export public **SAM v2 – Source authentique des médicaments (Belgique)**.
La version et la date de l'export utilisé figurent dans chaque [publication](../../releases/latest) et dans `derniere-version.json`.

<p>
<img src="logos/afmps-fagg.jpg" alt="AFMPS" height="48">
<img src="logos/bcfi.png" alt="CBIP" height="48">
<img src="logos/logoinamiriziv.gif" alt="INAMI" height="48">
<img src="logos/fodeco.png" alt="SPF Économie" height="48">
</p>

Gestionnaires de la source : AFMPS, CBIP, INAMI et SPF Économie. Portail : <https://www.samportal.be>.

**Cette réutilisation n'a pas de caractère officiel et n'a pas été approuvée par les gestionnaires de SAM.** Les données peuvent être
incomplètes ou dépassées. Elles ne sont pas un conseil médical. En cas de doute, demandez à votre médecin ou à votre pharmacie.

## Conditions
En utilisant ces données, vous acceptez le [contrat de licence SAM du 8 juin 2023](contrat-licence-SAM-20230608.docx), qui s'applique aussi à
toute personne qui les réutilise : source, version, date et logos visibles, données non modifiées, contrat transmis aux réutilisateurs suivants.

## Contenu
- `catalogue-1.json` : manifeste (version, date, nombre de boîtes, taille, empreinte SHA-256).
- `catalog-NUMÉRO.sqlite` : boîtes commercialisées avec un code CNK pour l'officine.

Présentation seulement : espaces regroupés, unités écrites en clair, zéros inutiles retirés, boîtes identiques regroupées.
`suggested_units` et `suggested_unit` sont calculés et ne viennent pas de SAM.
