# inventaire/views_nettoyage.py
# ===================================================================
# PAGE ADMINISTRATEUR : NETTOYAGE DE L'ESPACE DISQUE (dossier media)
# Analyse sans rien modifier, puis actions confirmées une par une et journalisées.
# ===================================================================

import logging                                                       # journal technique

from django.contrib import messages                                  # messages utilisateur
from django.contrib.auth.decorators import login_required            # connexion obligatoire
from django.http import JsonResponse                                 # réponses AJAX
from django.shortcuts import render, redirect                        # rendu / redirection
from django.views.decorators.cache import never_cache                # jamais de cache
from django.views.decorators.http import require_POST               # POST uniquement

from common.utils import log_user_action                             # journalisation des actions
from inventaire.services import nettoyage_media as nm                # logique de nettoyage

logger = logging.getLogger(__name__)                                 # logger du module

HABILITATIONS_NETTOYAGE = ('admin_principal', 'serv_info')           # qui peut nettoyer l'espace disque


def peut_nettoyer(user):
    """Administrateur principal ou Service Informatique uniquement."""
    return bool(user and user.is_authenticated and
                (user.is_superuser or getattr(user, 'habilitation', None) in HABILITATIONS_NETTOYAGE))


@login_required
@never_cache
def nettoyage_espace(request):
    """Affiche ce qui peut être nettoyé (analyse sans modification)."""
    if not peut_nettoyer(request.user):
        messages.error(request, "Accès réservé à l'administrateur.")
        return redirect('common:dashboard')
    try:
        heures = max(1, int(request.GET.get('heures', 24)))          # âge mini des temporaires
    except ValueError:
        heures = 24
    analyse = nm.analyser(heures_temp=heures)
    log_user_action(request.user, "Consultation nettoyage espace disque",
                    f"media: {analyse['total_txt']} | temp: {analyse['temp']['taille_txt']} | "
                    f"à compresser: {analyse['compression']['taille_txt']} | orphelins: {analyse['orphelins']['taille_txt']}", request)
    return render(request, 'inventaire/nettoyage_espace.html', {
        'analyse': analyse, 'heures': heures, 'title': "Nettoyage de l'espace disque"})


@login_required
@require_POST
@never_cache
def nettoyage_action(request):
    """Exécute une action de nettoyage (temp / compresser / orphelins) et renvoie le résultat en JSON."""
    user = request.user
    if not peut_nettoyer(user):
        return JsonResponse({'ok': False, 'erreur': "Accès refusé"}, status=403)
    action = request.POST.get('action')
    try:
        if action == 'temp':
            heures = max(1, int(request.POST.get('heures', 24)))
            n, o = nm.nettoyer_temp(heures)
            log_user_action(user, "Nettoyage fichiers temporaires", f"{n} fichier(s), {nm.formater_taille(o)} libérés (> {heures} h)", request)
            return JsonResponse({'ok': True, 'fait': n, 'libere': o, 'libere_txt': nm.formater_taille(o), 'restants': 0})
        if action == 'compresser':
            r = nm.compresser_lot()
            if r['traites']:
                log_user_action(user, "Compression images (lot)", f"{r['traites']} image(s), {nm.formater_taille(r['gagne'])} gagnés, {r['restants']} restantes", request)
            return JsonResponse({'ok': True, 'fait': r['traites'], 'libere': r['gagne'],
                                 'libere_txt': nm.formater_taille(r['gagne']), 'restants': r['restants']})
        if action == 'orphelins':
            if request.POST.get('confirmation') != 'SUPPRIMER':     # garde-fou : confirmation explicite
                return JsonResponse({'ok': False, 'erreur': "Confirmation manquante"}, status=400)
            n, o = nm.supprimer_orphelins()
            log_user_action(user, "Suppression fichiers orphelins", f"{n} fichier(s), {nm.formater_taille(o)} libérés", request)
            return JsonResponse({'ok': True, 'fait': n, 'libere': o, 'libere_txt': nm.formater_taille(o), 'restants': 0})
        return JsonResponse({'ok': False, 'erreur': "Action inconnue"}, status=400)
    except Exception as e:                                           # on renvoie l'erreur au lieu d'un 500 muet
        logger.error("Erreur nettoyage (%s): %s", action, e, exc_info=True)
        return JsonResponse({'ok': False, 'erreur': str(e)}, status=500)
