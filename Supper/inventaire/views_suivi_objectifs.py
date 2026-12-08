# inventaire/views_suivi_objectifs.py
# ÉTAT DE SUIVI DES RECETTES PAR RAPPORT AUX OBJECTIFS + IMPORT DES OBJECTIFS MENSUELS.
# - suivi_objectifs : objectif / réalisé / reste / taux sur une période, pour un poste ou tous, péage et/ou pesage ;
#                     export Excel et version imprimable.
# - import_objectifs_mensuels : charge la colonne « Objectif <mois> <année> » d'un fichier Excel (péage + pesage).

import calendar  # Dernier jour du mois
import datetime  # Dates
from decimal import Decimal  # Montants exacts

from django.contrib import messages  # Messages utilisateur
from django.contrib.auth.decorators import login_required  # Accès authentifié
from django.http import HttpResponse  # Export Excel
from django.shortcuts import redirect, render  # Rendu et redirection
from django.urls import reverse  # Résolution des URL
from django.utils import timezone  # Date du jour

from common.permissions import get_postes_accessibles, has_permission, is_admin_user  # Contrôle d'accès
from common.utils import log_user_action  # Journalisation
from inventaire.models_objectifs_mensuels import ObjectifMensuel  # Objectifs mensuels
from inventaire.services import suivi_objectifs as so  # Calculs
from inventaire.views_objectifs_excel import _lire_excel, _rapprocher  # Lecture / rapprochement Excel

CLE_SESSION = 'import_objectifs_mensuels_simulation'  # Clé de session de la simulation


def _peut_voir(user, type_poste):
    """Droit de consultation des objectifs (administrateurs ou permissions objectifs péage / pesage)."""
    if user.is_superuser or is_admin_user(user):
        return True
    if type_poste == 'pesage':
        return has_permission(user, 'peut_voir_objectifs_pesage')
    if type_poste == 'peage':
        return has_permission(user, 'peut_voir_objectifs_peage')
    return has_permission(user, 'peut_voir_objectifs_peage') or has_permission(user, 'peut_voir_objectifs_pesage')


def _date(texte, defaut):
    """Lit AAAA-MM-JJ ; valeur par défaut si vide ou invalide."""
    try:
        return datetime.date.fromisoformat((texte or '').strip())
    except ValueError:
        return defaut


@login_required
def suivi_objectifs(request):
    """Page d'état : choix du type (péage / pesage / tous), du poste (un ou tous), de la période et de la base d'objectif."""
    user = request.user
    g = request.GET
    type_poste = g.get('type') if g.get('type') in ('peage', 'pesage') else 'tous'
    if not _peut_voir(user, type_poste):
        messages.error(request, "Vous n'avez pas la permission de voir le suivi des objectifs.")
        return redirect('common:dashboard')
    aujourdhui = timezone.localdate()
    debut = _date(g.get('date_debut'), aujourdhui.replace(day=1))
    fin = _date(g.get('date_fin'), aujourdhui)
    base = 'annuel' if g.get('base') == 'annuel' else 'mensuel'
    jour = _date(g.get('jour'), min(aujourdhui, fin))  # Jour de la « réalisation du jour » (par défaut : aujourd'hui, plafonné à la fin de période)
    types = ['peage', 'pesage'] if type_poste == 'tous' else [type_poste]
    types = [t for t in types if _peut_voir(user, t)]
    postes_dispo = [p for t in types for p in get_postes_accessibles(user, type_poste=t).select_related('region').order_by('region__nom', 'nom')]
    poste_id = g.get('poste', '')
    postes = [p for p in postes_dispo if str(p.pk) == poste_id] if poste_id.isdigit() else postes_dispo
    erreur, etat = None, None
    if debut > fin:
        erreur = "La date de départ doit être antérieure ou égale à la date d'arrivée."
    elif postes:
        etat = so.etat_suivi(postes, debut, fin, base, jour)
        if g.get('export') == 'xlsx':
            log_user_action(user, "EXPORT_SUIVI_OBJECTIFS", f"{type_poste} {debut}→{fin} base={base}", request)
            return _export_xlsx(etat, debut, fin, base, jour)
    contexte = {'type': type_poste, 'postes_dispo': postes_dispo, 'poste_id': poste_id, 'date_debut': debut, 'date_fin': fin, 'jour': jour,
                'base': base, 'etat': etat, 'erreur': erreur, 'imprimer': g.get('imprimer') == '1',
                'sans_obj_mensuel': bool(etat) and base == 'mensuel' and any(l['mois_sans_objectif'] for l in etat['lignes']),
                'peut_importer': user.is_superuser or is_admin_user(user), 'date_edition': timezone.localtime(), 'title': "Suivi des objectifs"}
    return render(request, 'inventaire/suivi_objectifs.html', contexte)


def _export_xlsx(etat, debut, fin, base, jour):
    """Export Excel du tableau de suivi (une ligne par poste + totaux)."""
    import openpyxl
    from openpyxl.styles import Font
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Suivi des objectifs"
    ws.append([f"Suivi des objectifs du {debut:%d/%m/%Y} au {fin:%d/%m/%Y} (base {base})"])
    ws['A1'].font = Font(bold=True)
    ws.append(['Type', 'Région', 'Poste / station', 'Objectif période', f'Réalisation du {jour:%d/%m/%Y}', 'Nature (jour)', 'Réalisation de la période',
               'Reste à réaliser', 'Taux %', 'dont reçus Campost', 'dont recettes (jours sans reversements)', 'Recettes déclarées (période)', 'Écart reçus Campost − déclarées (négatif = manquant)', 'Source', 'Objectif annuel', 'Réalisé depuis le 1er janvier', 'Taux annuel %'])
    for c in ws[2]:
        c.font = Font(bold=True)
    for l in etat['lignes']:
        ws.append([l['type'], l['region'], l['poste'].nom, int(l['objectif']), int(l['realise_jour']), l['mode_jour_libelle'], int(l['realise']),
                   int(l['reste']), round(l['taux'], 1), int(l['realise_quittance']), int(l['realise_recettes']), int(l['recettes_declarees']), int(l['ecart_reversement']), l['source_libelle'],
                   int(l['objectif_annuel']), int(l['realise_annee']), round(l['taux_annuel'], 1)])
    for nom, t in list(etat['par_type'].items()) + [('TOTAL', etat['total'])]:
        ws.append([nom.upper(), '', '', int(t['objectif']), int(t['realise_jour']), '', int(t['realise']), int(t['reste']), round(t['taux'], 1),
                   int(t['realise_quittance']), int(t['realise_recettes']), int(t['recettes_declarees']), int(t['ecart_reversement']), '', int(t['objectif_annuel']), int(t['realise_annee']), round(t['taux_annuel'], 1)])
        for c in ws[ws.max_row]:
            c.font = Font(bold=True)
    for col, w in zip('ABCDEFGHIJKLMNOPQ', (9, 14, 28, 16, 16, 18, 26, 16, 18, 16, 9, 20, 16, 22, 12, 20, 22)):
        ws.column_dimensions[col].width = w
    rep = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    rep['Content-Disposition'] = f'attachment; filename="suivi_objectifs_{debut:%Y%m%d}_{fin:%Y%m%d}.xlsx"'
    wb.save(rep)
    return rep


@login_required
def import_objectifs_mensuels(request):
    """Import des objectifs d'un mois (péage ET pesage) depuis un fichier Excel : simulation puis confirmation."""
    user = request.user
    if not (user.is_superuser or is_admin_user(user)):
        messages.error(request, "Vous n'avez pas la permission d'importer les objectifs.")
        return redirect('common:dashboard')
    aujourdhui = timezone.localdate()
    try:
        annee = int(request.POST.get('annee') or request.GET.get('annee') or aujourdhui.year)
        mois = int(request.POST.get('mois') or request.GET.get('mois') or aujourdhui.month)
        assert 1 <= mois <= 12
    except (ValueError, AssertionError):
        annee, mois = aujourdhui.year, aujourdhui.month
    contexte = {'annee': annee, 'mois': mois, 'mois_liste': list(enumerate(so.MOIS_FR, start=1)), 'simulation': None,
                'title': "Import des objectifs mensuels"}
    if request.method == 'POST' and request.POST.get('confirmer'):
        donnees = request.session.pop(CLE_SESSION, None)
        if not donnees or donnees['annee'] != annee or donnees['mois'] != mois:
            messages.error(request, "Simulation expirée : veuillez recharger le fichier.")
            return redirect(f"{request.path}?annee={annee}&mois={mois}")
        crees = modifies = 0
        for l in donnees['lignes']:
            _, cree = ObjectifMensuel.objects.update_or_create(
                poste_id=l['poste_id'], annee=annee, mois=mois, defaults={'montant_objectif': Decimal(l['montant']), 'cree_par': user})
            crees, modifies = (crees + 1, modifies) if cree else (crees, modifies + 1)
        log_user_action(user, "IMPORT_OBJECTIFS_MENSUELS", f"{mois:02d}/{annee} | {crees} créés, {modifies} modifiés | {donnees.get('fichier', '')}", request)
        messages.success(request, f"Import terminé : {crees} objectifs créés, {modifies} modifiés pour {so.MOIS_FR[mois - 1]} {annee}.")
        return redirect(f"{reverse('inventaire:suivi_objectifs')}?type=tous&date_debut={annee}-{mois:02d}-01&date_fin="
                        f"{annee}-{mois:02d}-{calendar.monthrange(annee, mois)[1]:02d}")
    if request.method == 'POST' and request.FILES.get('fichier'):
        fichier = request.FILES['fichier']
        mot = _normaliser_mois(so.MOIS_FR[mois - 1])
        trouvees, zeros, introuvables, erreurs = [], [], [], []
        for t in ('peage', 'pesage'):
            lignes, erreur = _lire_excel(fichier, t, mois_mot=mot)
            fichier.seek(0)  # Relecture du même fichier pour l'autre type
            if erreur:
                erreurs.append(f"{'Péage' if t == 'peage' else 'Pesage'} : colonne « Objectif {so.MOIS_FR[mois - 1]} » introuvable.")
                continue
            tr, ze, intr = _rapprocher(lignes, t)
            for x in tr:
                x['type'] = t
            trouvees += tr
            zeros += ze
            introuvables += intr
        for e in erreurs:
            messages.warning(request, e)
        if trouvees:
            anciens = {o.poste_id: o.montant_objectif for o in ObjectifMensuel.objects.filter(annee=annee, mois=mois)}
            for x in trouvees:
                x['ancien'] = str(anciens.get(x['poste_id'], '0'))
            request.session[CLE_SESSION] = {'annee': annee, 'mois': mois, 'fichier': fichier.name, 'lignes': trouvees}
            contexte['simulation'] = {'trouvees': trouvees, 'zeros': zeros, 'introuvables': introuvables, 'fichier': fichier.name,
                                      'total': sum((Decimal(x['montant']) for x in trouvees), Decimal('0'))}
        else:
            messages.error(request, "Aucun objectif exploitable dans ce fichier pour ce mois.")
    return render(request, 'inventaire/import_objectifs_mensuels.html', contexte)


def _normaliser_mois(nom):
    """'décembre' -> 'DECEMBRE' (comparaison sans accents avec les en-têtes Excel)."""
    import unicodedata
    return unicodedata.normalize('NFD', nom).encode('ascii', 'ignore').decode().upper()
