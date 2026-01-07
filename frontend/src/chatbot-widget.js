/**
 * ChatbotWidget - Main controller that orchestrates all components
 * This is the entry point and public API
 */

(function () {
    'use strict';

    class ChatbotWidget {
        constructor() {
            this.config = null;
            this.sessionManager = null;
            this.apiClient = null;
            this.uiManager = null;
            this.initialized = false;
        }

        /**
         * Initialize the chatbot widget
         * @param {Object} userConfig - User configuration
         */
        init(userConfig = {}) {
            if (this.initialized) {
                console.warn('Chatbot already initialized');
                return;
            }

            // Merge user config with defaults
            this.config = { ...window.ChatbotConfig, ...userConfig };
            this.config.expiryDays = this.config.sessionExpiryDays; // For SessionManager

            // Initialize components
            this.sessionManager = new window.SessionManager(this.config);
            this.apiClient = new window.APIClient(this.config);
            this.uiManager = new window.UIManager(this.config);

            // Initialize UI
            this.uiManager.init();

            // Set up event listeners
            this._setupEventListeners();

            // Initialize session
            this._initializeSession();

            // Show greeting
            this.uiManager.showGreeting();

            this.initialized = true;
            console.log('Chatbot widget initialized successfully');
        }

        /**
         * Initialize session (handle returning users)
         */
        async _initializeSession() {
            const session = this.sessionManager.getOrCreateSession();

            // If returning user with lead_id, initialize backend session
            if (session.isReturning && session.lead_id) {
                console.log('Returning user detected, initializing session with lead_id');
                await this.apiClient.initSession(session.session_id, session.lead_id);
            }
        }

        /**
         * Setup all event listeners
         */
        _setupEventListeners() {
            // Toggle button
            this.uiManager.toggleButton.addEventListener('click', () => {
                this.uiManager.toggle();
            });

            // Close button
            const closeBtn = this.uiManager.widgetContainer.querySelector('.chatbot-close-btn');
            closeBtn.addEventListener('click', () => {
                this.uiManager.close();
            });

            // Send button
            this.uiManager.sendButton.addEventListener('click', () => {
                this._handleSendMessage();
            });

            // Input field - Enter key
            this.uiManager.inputField.addEventListener('keypress', (e) => {
                if (e.key === 'Enter' && !e.shiftKey) {
                    e.preventDefault();
                    this._handleSendMessage();
                }
            });

            // Input field - Update activity on typing
            this.uiManager.inputField.addEventListener('input', () => {
                this.sessionManager.updateActivity();
            });
        }

        /**
         * Handle sending a message
         */
        async _handleSendMessage() {
            const message = this.uiManager.getInputValue();

            if (!message) {
                return;
            }

            // Add user message to UI
            this.uiManager.addUserMessage(message);
            this.uiManager.clearInput();
            this.uiManager.disableInput();

            // Show typing indicator
            this.uiManager.showTypingIndicator();

            // Update activity
            this.sessionManager.updateActivity();

            // Send to backend
            const sessionId = this.sessionManager.getSessionId();

            await this.apiClient.sendMessage(message, sessionId, {
                onToken: (content, node) => {
                    // Remove typing indicator on first token
                    this.uiManager.hideTypingIndicator();

                    // Start AI message if not started
                    if (!this.uiManager.currentAIMessageElement) {
                        this.uiManager.startAIMessage();
                    }

                    // Append token
                    this.uiManager.appendToAIMessage(content);
                },

                onToolResult: (toolName, content) => {
                    console.log(`Tool ${toolName} executed:`, content);

                    // Check if lead was captured
                    if (toolName === 'check_lead' || toolName === 'create_lead') {
                        this._handleLeadCapture(content);
                    }
                },

                onComplete: () => {
                    console.log('Message stream complete');
                    this.uiManager.hideTypingIndicator();
                    this.uiManager.finishAIMessage();
                    this.uiManager.enableInput();
                    this.uiManager.focusInput();
                },

                onError: (error) => {
                    console.error('Error sending message:', error);
                    this.uiManager.hideTypingIndicator();
                    this.uiManager.showError('Failed to send message. Please try again.');
                    this.uiManager.enableInput();
                    this.uiManager.focusInput();
                }
            });
        }

        /**
         * Handle lead capture from tool results
         * @param {string} toolContent - Tool result content (JSON string)
         */
        _handleLeadCapture(toolContent) {
            try {
                let data = toolContent;

                // Parse JSON string
                if (typeof data === 'string') {
                    data = JSON.parse(data);
                }

                // Handle array format: [{type: 'text', text: '...'}]
                if (Array.isArray(data) && data.length > 0) {
                    const item = data[0];
                    if (item.text && typeof item.text === 'string') {
                        data = JSON.parse(item.text);
                    } else if (typeof item === 'object') {
                        data = item;
                    }
                }

                // Handle single object with text field: {type: 'text', text: '...'}
                if (data.type === 'text' && data.text) {
                    data = JSON.parse(data.text);
                }

                // Check if lead was successfully captured
                if (data.status === 'success' && data.lead_id) {
                    console.log('Lead captured:', data.lead_id);

                    // Update session with lead info
                    this.sessionManager.updateLeadInfo(
                        data.lead_id,
                        data.phone || null,
                        data.email || null,
                        data.name || null
                    );
                }
            } catch (e) {
                // Only log unexpected errors
                if (!String(toolContent).includes('"status":"not_found"')) {
                    console.error('Error parsing lead capture data:', e, toolContent);
                }
            }
        }

        /**
         * Public API: Send message programmatically
         */
        sendMessage(message) {
            if (!this.initialized) {
                console.error('Widget not initialized');
                return;
            }

            this.uiManager.inputField.value = message;
            this._handleSendMessage();
        }

        /**
         * Public API: Open widget
         */
        open() {
            if (!this.initialized) {
                console.error('Widget not initialized');
                return;
            }
            this.uiManager.open();
        }

        /**
         * Public API: Close widget
         */
        close() {
            if (!this.initialized) {
                console.error('Widget not initialized');
                return;
            }
            this.uiManager.close();
        }

        /**
         * Public API: Clear session
         */
        clearSession() {
            if (!this.initialized) {
                console.error('Widget not initialized');
                return;
            }
            this.sessionManager.clearSession();
            console.log('Session cleared. Refresh page to start new session.');
        }

        /**
         * Public API: Get session info (for debugging)
         */
        getSessionInfo() {
            if (!this.initialized) {
                console.error('Widget not initialized');
                return null;
            }

            return {
                session_id: this.sessionManager.getSessionId(),
                lead_id: this.sessionManager.getLeadId(),
                is_returning: this.sessionManager.isReturningUser()
            };
        }
    }

    // Create global instance
    window.ChatbotWidget = new ChatbotWidget();

    // Auto-initialize on DOMContentLoaded if config exists
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', () => {
            // Check if auto-init config is provided
            if (window.ChatbotAutoInit) {
                window.ChatbotWidget.init(window.ChatbotAutoInit);
            }
        });
    }

})();
