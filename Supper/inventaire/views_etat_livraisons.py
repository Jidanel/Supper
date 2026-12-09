# inventaire/views_etat_livraisons.py
# ===================================================================
# ÉTAT DES COMMANDES ET LIVRAISONS PAR POSTE
# Pour chaque poste : une ligne par commande de l'exercice (carnets commandés, livrés, reste à livrer, taux),
# puis le total de l'exercice du poste ; un total général en fin d'état.
# Source des carnets livrés : DetailCommandePoste.carnets_livres (mis à jour à chaque livraison).
# ===================================================================

from collections import OrderedDict                           # postes dans l'ordre d'affichage

from django.contrib import messages                           # messages utilisateur
from django.contrib.auth.decorators import login_required     # connexion obligatoire
from django.http import HttpResponse                          # export Excel
from django.shortcuts import render, redirect                 # rendu / redirection
from django.utils import timezone                             # année courante

from accounts.models import Poste, Region                     # postes et régions
from common.utils import log_user_action                      # journalisation
from inventaire.models_commandes import CommandeTickets, DetailCommandePoste   # commandes et détails par poste
from inventaire.views_commandes import peut_gerer_livraisons  # mêmes habilitations que les livraisons


def _ordinal(n):
    """1 -> « 1ère commande », 2 -> « 2e commande »..."""
    return f"{n}ère commande" if n == 1 else f"{n}e commande"


def _taux(livres, commandes):
    """Taux de livraison en % (0 si rien commandé)."""
    return round(livres / commandes * 100, 1) if commandes else 0.0


def construire_etat(exercice, region_id=None, poste_id=None, inclure_annulees=False):
    """Retourne {'postes': [...], 'total': {...}}. Chaque poste : lignes (une par commande) + totaux de l'exercice."""
    details = DetailCommandePoste.objects.filter(commande__exercice=exercice).select_related('commande', 'commande__commande_parent', 'poste', 'poste__region').prefetch_related('commande__reajustements')
    if not inclure_annulees:
        details = details.exclude(commande__statut__in=('annulee', 'brouillon'))   # commandes non effectives ignorées
    if region_id:
        details = details.filter(poste__region_id=region_id)
    if poste_id:
        details = details.filter(poste_id=poste_id)
    groupes = OrderedDict()
    for d in details.order_by('poste__region__nom', 'poste__nom', 'commande__numero_commande', 'commande__numero_supplement'):
        g = groupes.setdefault(d.poste_id, {'poste': d.poste, 'region': getattr(d.poste.region, 'nom', '') or '', 'lignes': []})
        cmd, c, l = d.commande, d.nombre_carnets or 0, d.carnets_livres or 0
        g['lignes'].append({'commande': cmd, 'libelle': cmd.libelle_affichage, 'periode': cmd.get_periode_display_complet(),
                            'statut': cmd.get_statut_display(), 'commandes': c, 'livres': l, 'reste': max(0, c - l), 'taux': _taux(l, c)})
    postes = []
    for g in groupes.values():
        c, l = sum(x['commandes'] for x in g['lignes']), sum(x['livres'] for x in g['lignes'])
        g.update({'total_commandes': c, 'total_livres': l, 'total_reste': max(0, c - l), 'total_taux': _taux(l, c), 'nb_commandes': len(g['lignes'])})
        postes.append(g)
    c, l = sum(p['total_commandes'] for p in postes), sum(p['total_livres'] for p in postes)
    return {'postes': postes, 'total': {'commandes': c, 'livres': l, 'reste': max(0, c - l), 'taux': _taux(l, c), 'nb_postes': len(postes),
                                        'nb_soldes': sum(1 for p in postes if p['total_commandes'] and p['total_reste'] == 0)}}


@login_required
def etat_commandes_livraisons(request):
    """Page de l'état (filtres : exercice, région, poste) + export Excel (?export=xlsx)."""
    user = request.user
    if not peut_gerer_livraisons(user):
        messages.error(request, "Vous n'avez pas la permission d'accéder à cet état.")
        return redirect('common:dashboard')
    g = request.GET
    exercices = sorted(set(CommandeTickets.objects.values_list('exercice', flat=True)), reverse=True) or [timezone.localdate().year]
    exercice = int(g['exercice']) if g.get('exercice', '').isdigit() else exercices[0]   # défaut : exercice le plus récent
    region_id = int(g['region']) if g.get('region', '').isdigit() else None
    poste_id = int(g['poste']) if g.get('poste', '').isdigit() else None
    etat = construire_etat(exercice, region_id, poste_id)
    log_user_action(user, "Consultation état commandes/livraisons", f"Exercice: {exercice} | Postes: {etat['total']['nb_postes']}", request)
    if g.get('export') == 'xlsx':
        return _export_xlsx(etat, exercice)
    postes_liste = Poste.objects.filter(id__in=DetailCommandePoste.objects.filter(commande__exercice=exercice).values('poste_id')).order_by('nom')
    return render(request, 'inventaire/commandes/etat_postes.html', {
        'etat': etat, 'exercice': exercice, 'exercices': exercices, 'regions': Region.objects.order_by('nom'), 'postes': postes_liste,
        'region_id': region_id, 'poste_id': poste_id, 'qs': request.GET.urlencode(), 'maintenant': timezone.localtime()})


def _export_xlsx(etat, exercice):
    """Export Excel : une ligne par commande de poste, une ligne de total par poste, total général."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    wb = Workbook(); ws = wb.active; ws.title = f"Commandes {exercice}"
    ws.append(['Région', 'Poste', 'Commande', 'Période', 'Statut', 'Carnets commandés', 'Carnets livrés', 'Reste à livrer', 'Taux %'])
    for c in ws[1]:
        c.font = Font(bold=True)
    gris = PatternFill('solid', fgColor='E8EEF4')
    for p in etat['postes']:
        for l in p['lignes']:
            ws.append([p['region'], p['poste'].nom, l['libelle'], l['periode'], l['statut'], l['commandes'], l['livres'], l['reste'], l['taux']])
        ws.append([p['region'], p['poste'].nom, f"TOTAL EXERCICE {exercice}", '', '', p['total_commandes'], p['total_livres'], p['total_reste'], p['total_taux']])
        for c in ws[ws.max_row]:
            c.font = Font(bold=True); c.fill = gris
    t = etat['total']
    ws.append(['TOTAL GÉNÉRAL', '', '', '', '', t['commandes'], t['livres'], t['reste'], t['taux']])
    for c in ws[ws.max_row]:
        c.font = Font(bold=True)
    for col, w in zip('ABCDEFGHI', (16, 26, 28, 20, 20, 18, 16, 16, 10)):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = 'A2'
    rep = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    rep['Content-Disposition'] = f'attachment; filename="etat_commandes_livraisons_{exercice}.xlsx"'
    wb.save(rep)
    return rep
