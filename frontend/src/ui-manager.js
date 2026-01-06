/**
 * UIManager - Handles all DOM manipulation and rendering
 * Creates and manages the widget UI
 */

class UIManager {
    constructor(config) {
        this.config = config;
        this.widgetContainer = null;
        this.messagesContainer = null;
        this.inputField = null;
        this.sendButton = null;
        this.toggleButton = null;
        this.isOpen = false;
        this.currentAIMessageElement = null;
    }

    /**
     * Initialize and inject the widget into the page
     */
    init() {
        // Create widget HTML
        this.widgetContainer = this._createWidgetHTML();
        document.body.appendChild(this.widgetContainer);

        // Get references to key elements
        this.messagesContainer = this.widgetContainer.querySelector('.chatbot-messages');
        this.inputField = this.widgetContainer.querySelector('.chatbot-input');
        this.sendButton = this.widgetContainer.querySelector('.chatbot-send-btn');
        this.toggleButton = document.querySelector('.chatbot-toggle-btn');

        // Apply configuration
        this._applyConfig();

        console.log('UI initialized');
    }

    /**
     * Create the widget HTML structure
     */
    _createWidgetHTML() {
        const container = document.createElement('div');
        container.className = 'chatbot-widget-container';
        container.innerHTML = `
            <!-- Toggle Button (chat bubble) -->
            <button class="chatbot-toggle-btn" aria-label="Toggle chat">
                <svg class="chatbot-icon-open" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor">
                    <path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"></path>
                </svg>
                <svg class="chatbot-icon-close" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" style="display:none;">
                    <line x1="18" y1="6" x2="6" y2="18"></line>
                    <line x1="6" y1="6" x2="18" y2="18"></line>
                </svg>
            </button>

            <!-- Main Widget -->
            <div class="chatbot-widget" style="display: none;">
                <!-- Header -->
                <div class="chatbot-header">
                    <div class="chatbot-header-content">
                        <div class="chatbot-avatar">
                            <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor">
                                <path d="M12 2a10 10 0 1 0 10 10A10 10 0 0 0 12 2zm0 18a8 8 0 1 1 8-8 8 8 0 0 1-8 8z"/>
                                <circle cx="12" cy="12" r="3"/>
                            </svg>
                        </div>
                        <div class="chatbot-header-text">
                            <div class="chatbot-title">Education Assistant</div>
                            <div class="chatbot-status">
                                <span class="chatbot-status-dot"></span>
                                Online
                            </div>
                        </div>
                    </div>
                    <button class="chatbot-close-btn" aria-label="Close chat">
                        <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor">
                            <line x1="18" y1="6" x2="6" y2="18"></line>
                            <line x1="6" y1="6" x2="18" y2="18"></line>
                        </svg>
                    </button>
                </div>

                <!-- Messages Area -->
                <div class="chatbot-messages">
                    <!-- Messages will be added here dynamically -->
                </div>

                <!-- Input Area -->
                <div class="chatbot-input-area">
                    <input 
                        type="text" 
                        class="chatbot-input" 
                        placeholder="${this.config.placeholder}"
                        aria-label="Type your message"
                    />
                    <button class="chatbot-send-btn" aria-label="Send message">
                        <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor">
                            <line x1="22" y1="2" x2="11" y2="13"></line>
                            <polygon points="22 2 15 22 11 13 2 9 22 2"></polygon>
                        </svg>
                    </button>
                </div>

                <!-- Powered by (optional) -->
                <div class="chatbot-footer">
                    <span class="chatbot-powered-by">Powered by AI</span>
                </div>
            </div>
        `;
        return container;
    }

    /**
     * Apply configuration (colors, position, etc.)
     */
    _applyConfig() {
        const widget = this.widgetContainer.querySelector('.chatbot-widget');
        const toggleBtn = this.toggleButton;

        // Set position
        if (this.config.position === 'bottom-left') {
            this.widgetContainer.style.left = '24px';
            this.widgetContainer.style.right = 'auto';
        }

        // Set primary color
        const root = document.documentElement;
        root.style.setProperty('--chatbot-primary-color', this.config.primaryColor);

        // Set theme
        if (this.config.theme === 'dark') {
            widget.classList.add('chatbot-dark-theme');
        }

        // Set dimensions
        widget.style.width = this.config.width;
        widget.style.height = this.config.height;
    }

    /**
     * Add a user message to the chat
     */
    addUserMessage(text) {
        const messageDiv = document.createElement('div');
        messageDiv.className = 'chatbot-message chatbot-message-user';
        messageDiv.innerHTML = `
            <div class="chatbot-message-content">${this._escapeHtml(text)}</div>
            <div class="chatbot-message-time">${this._getTimeString()}</div>
        `;

        this.messagesContainer.appendChild(messageDiv);
        this._scrollToBottom();
    }

    /**
     * Start an AI message (for streaming)
     */
    startAIMessage() {
        const messageDiv = document.createElement('div');
        messageDiv.className = 'chatbot-message chatbot-message-ai';
        messageDiv.innerHTML = `
            <div class="chatbot-message-avatar">
                <svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor">
                    <circle cx="12" cy="12" r="10"/>
                </svg>
            </div>
            <div class="chatbot-message-bubble">
                <div class="chatbot-message-content"></div>
                <div class="chatbot-message-time">${this._getTimeString()}</div>
            </div>
        `;

        this.messagesContainer.appendChild(messageDiv);
        this.currentAIMessageElement = messageDiv.querySelector('.chatbot-message-content');
        this._scrollToBottom();

        return this.currentAIMessageElement;
    }

    /**
     * Append token to current AI message (streaming)
     */
    appendToAIMessage(token) {
        if (this.currentAIMessageElement) {
            this.currentAIMessageElement.textContent += token;
            this._scrollToBottom();
        }
    }

    /**
     * Finish AI message
     */
    finishAIMessage() {
        this.currentAIMessageElement = null;
    }

    /**
     * Show typing indicator
     */
    showTypingIndicator() {
        const typingDiv = document.createElement('div');
        typingDiv.className = 'chatbot-typing-indicator';
        typingDiv.innerHTML = `
            <div class="chatbot-message-avatar">
                <svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor">
                    <circle cx="12" cy="12" r="10"/>
                </svg>
            </div>
            <div class="chatbot-typing-dots">
                <span></span>
                <span></span>
                <span></span>
            </div>
        `;
        typingDiv.id = 'chatbot-typing';
        this.messagesContainer.appendChild(typingDiv);
        this._scrollToBottom();
    }

    /**
     * Hide typing indicator
     */
    hideTypingIndicator() {
        const typingDiv = document.getElementById('chatbot-typing');
        if (typingDiv) {
            typingDiv.remove();
        }
    }

    /**
     * Show greeting message
     */
    showGreeting() {
        const messageDiv = document.createElement('div');
        messageDiv.className = 'chatbot-message chatbot-message-ai chatbot-greeting';
        messageDiv.innerHTML = `
            <div class="chatbot-message-avatar">
                <svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor">
                    <circle cx="12" cy="12" r="10"/>
                </svg>
            </div>
            <div class="chatbot-message-bubble">
                <div class="chatbot-message-content">${this._escapeHtml(this.config.greeting)}</div>
                <div class="chatbot-message-time">${this._getTimeString()}</div>
            </div>
        `;

        this.messagesContainer.appendChild(messageDiv);
    }

    /**
     * Show error message
     */
    showError(message) {
        const errorDiv = document.createElement('div');
        errorDiv.className = 'chatbot-error';
        errorDiv.textContent = message || 'Something went wrong. Please try again.';
        this.messagesContainer.appendChild(errorDiv);
        this._scrollToBottom();
    }

    /**
     * Clear input field
     */
    clearInput() {
        this.inputField.value = '';
    }

    /**
     * Get input value
     */
    getInputValue() {
        return this.inputField.value.trim();
    }

    /**
     * Set input focus
     */
    focusInput() {
        this.inputField.focus();
    }

    /**
     * Toggle widget open/closed
     */
    toggle() {
        if (this.isOpen) {
            this.close();
        } else {
            this.open();
        }
    }

    /**
     * Open widget
     */
    open() {
        const widget = this.widgetContainer.querySelector('.chatbot-widget');
        const iconOpen = this.toggleButton.querySelector('.chatbot-icon-open');
        const iconClose = this.toggleButton.querySelector('.chatbot-icon-close');

        widget.style.display = 'flex';
        iconOpen.style.display = 'none';
        iconClose.style.display = 'block';
        this.isOpen = true;

        this.focusInput();
    }

    /**
     * Close widget
     */
    close() {
        const widget = this.widgetContainer.querySelector('.chatbot-widget');
        const iconOpen = this.toggleButton.querySelector('.chatbot-icon-open');
        const iconClose = this.toggleButton.querySelector('.chatbot-icon-close');

        widget.style.display = 'none';
        iconOpen.style.display = 'block';
        iconClose.style.display = 'none';
        this.isOpen = false;
    }

    /**
     * Scroll messages to bottom
     */
    _scrollToBottom() {
        this.messagesContainer.scrollTop = this.messagesContainer.scrollHeight;
    }

    /**
     * Get current time string (HH:MM)
     */
    _getTimeString() {
        const now = new Date();
        const hours = now.getHours().toString().padStart(2, '0');
        const minutes = now.getMinutes().toString().padStart(2, '0');
        return `${hours}:${minutes}`;
    }

    /**
     * Escape HTML to prevent XSS
     */
    _escapeHtml(text) {
        const div = document.createElement('div');
        div.textContent = text;
        return div.innerHTML;
    }

    /**
     * Disable input (while processing)
     */
    disableInput() {
        this.inputField.disabled = true;
        this.sendButton.disabled = true;
    }

    /**
     * Enable input
     */
    enableInput() {
        this.inputField.disabled = false;
        this.sendButton.disabled = false;
    }
}

// Export for use in other modules
window.UIManager = UIManager;
